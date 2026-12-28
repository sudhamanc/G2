"""Six-phase fulfillment-pattern validator (design › Validation phases).

``validate(document, known_systems)`` is one pure function. Phases run in order
and **stop at the first phase that yields errors**; within a phase errors are
ordered by step position then field order; at most 20 are returned.

1. envelope/limits  2. uniqueness  3. per-step completeness (+ secret scan)
4. references  5. graph (cycles)  6. semantics (fan-out, compensation)
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from pydantic import TypeAdapter, ValidationError

from galaxy_fulfillment_dsl.durations import InvalidDurationError, parse_duration
from galaxy_fulfillment_dsl.models import DSL_VERSION, Step

__all__ = [
    "MAX_ERRORS",
    "MAX_PATTERN_BYTES",
    "MAX_STEPS",
    "ValidationIssue",
    "effective_graph",
    "fan_out_groups",
    "validate",
]

MAX_STEPS = 200
MAX_PATTERN_BYTES = 262_144
MAX_ERRORS = 20

type KnownSystems = Callable[[str], bool]
type Doc = dict[str, Any]

_STEP_ADAPTER: TypeAdapter[Any] = TypeAdapter(Step)
_ENVELOPE_KEYS = frozenset({"dslVersion", "steps"})

#: Required fields per kind, in the order errors are reported. A ``callSystem``
#: step has two target forms (system or capability); its completeness is handled
#: by :func:`_check_step_completeness` (ADR-0034).
_REQUIRED: dict[str, tuple[str, ...]] = {
    "callSystem": (),
    "waitForEvent": ("eventType",),
    "fanOut": ("repeats",),
    "manualTask": ("assigneeRole", "taskType"),
    "approval": ("approverRole",),
    "timer": ("duration",),
    "compensation": ("compensates",),
}
_RETRY_REQUIRED = (
    "maxAttempts",
    "initialInterval",
    "backoffCoefficient",
    "maxInterval",
)


@dataclass(frozen=True)
class ValidationIssue:
    """One validation error. ``message`` never echoes secret-shaped values."""

    code: str
    message: str
    step_id: str | None = None
    field: str | None = None

    def to_dict(self) -> dict[str, str]:
        out = {"code": self.code, "message": self.message}
        if self.step_id is not None:
            out["stepId"] = self.step_id
        if self.field is not None:
            out["field"] = self.field
        return out


def _issue(
    code: str, message: str, step: Doc | None = None, field: str | None = None
) -> ValidationIssue:
    sid = step.get("id") if step else None
    return ValidationIssue(code, message, sid if isinstance(sid, str) else None, field)


# --------------------------------------------------------------------------
# Public entry point
# --------------------------------------------------------------------------


def validate(document: object, known_systems: KnownSystems) -> list[ValidationIssue]:
    """All errors of the first failing phase (``[]`` when the document is valid)."""
    issues = _phase1_envelope(document)
    if issues:
        return issues[:MAX_ERRORS]
    assert isinstance(document, dict)
    steps: list[Doc] = document["steps"]
    phases: tuple[Callable[[list[Doc]], list[ValidationIssue]], ...] = (
        _phase2_uniqueness,
        _phase3_completeness,
        lambda s: _phase4_references(s, known_systems),
        _phase5_graph,
        _phase6_semantics,
    )
    for phase in phases:
        issues = phase(steps)
        if issues:
            return issues[:MAX_ERRORS]
    return []


# --------------------------------------------------------------------------
# Phase 1 — envelope and limits
# --------------------------------------------------------------------------


def _phase1_envelope(document: object) -> list[ValidationIssue]:
    if not isinstance(document, dict):
        return [_issue("InvalidStep", "The pattern document must be an object")]
    issues: list[ValidationIssue] = []
    for key in document:
        if key not in _ENVELOPE_KEYS:
            issues.append(
                _issue(
                    "InvalidStep",
                    f"Unknown property '{key}' in the pattern document",
                    field=str(key),
                )
            )
    if document.get("dslVersion") != DSL_VERSION:
        issues.append(
            _issue(
                "UnsupportedDslVersion",
                f"dslVersion must be '{DSL_VERSION}'",
                field="dslVersion",
            )
        )
    steps = document.get("steps")
    if not isinstance(steps, list) or not steps:
        issues.append(
            _issue("InvalidStep", "steps must be a non-empty array", field="steps")
        )
        return issues
    if len(steps) > MAX_STEPS:
        return [
            _issue(
                "LimitExceeded",
                f"A pattern may have at most {MAX_STEPS} steps",
                field="steps",
            )
        ]
    try:
        size = len(
            json.dumps(document, separators=(",", ":"), allow_nan=False).encode("utf-8")
        )
    except (TypeError, ValueError):
        return [_issue("InvalidStep", "The pattern document is not valid JSON data")]
    if size > MAX_PATTERN_BYTES:
        return [
            _issue(
                "LimitExceeded", f"A pattern may be at most {MAX_PATTERN_BYTES} bytes"
            )
        ]
    for index, step in enumerate(steps):
        issues.extend(_phase1_step(index, step))
    return issues


def _phase1_step(index: int, step: object) -> list[ValidationIssue]:
    if not isinstance(step, dict):
        return [_issue("InvalidStep", f"Step #{index} must be an object")]
    label = step.get("id") if isinstance(step.get("id"), str) else f"#{index}"
    try:
        _STEP_ADAPTER.validate_python(step)
    except ValidationError as exc:
        out: list[ValidationIssue] = []
        for err in exc.errors(include_input=False, include_url=False):
            if err["type"].startswith("union_tag"):
                out.append(
                    _issue(
                        "InvalidStep",
                        f"Step {label}: unknown or missing kind",
                        step,
                        "kind",
                    )
                )
                continue
            field = ".".join(str(p) for p in err["loc"][1:])
            if err["type"] == "missing" and field != "id":
                continue  # completeness is phase 3
            out.append(
                _issue(
                    "InvalidStep", f"Step {label}: {field}: {err['msg']}", step, field
                )
            )
        return out
    return []


# --------------------------------------------------------------------------
# Phase 2 — uniqueness
# --------------------------------------------------------------------------


def _phase2_uniqueness(steps: list[Doc]) -> list[ValidationIssue]:
    seen: set[str] = set()
    reported: set[str] = set()
    out: list[ValidationIssue] = []
    for step in steps:
        sid = step["id"]
        if sid in seen and sid not in reported:
            reported.add(sid)
            out.append(
                _issue("DuplicateStepId", f"Duplicate step id '{sid}'", step, "id")
            )
        seen.add(sid)
    return out


# --------------------------------------------------------------------------
# Phase 3 — per-step completeness, durations, retry policy, secret scan
# --------------------------------------------------------------------------


def _duration(
    step: Doc, field: str, value: object, out: list[ValidationIssue]
) -> int | None:
    try:
        return parse_duration(value)
    except InvalidDurationError as exc:
        shown = value if isinstance(value, str) and len(value) <= 40 else "<invalid>"
        out.append(
            _issue(
                "InvalidDuration",
                f"Step {step['id']}: {field} '{shown}' is invalid: {exc}",
                step,
                field,
            )
        )
        return None


def _retry_issue(step: Doc, field: str, text: str) -> ValidationIssue:
    return _issue(
        "InvalidRetryPolicy",
        f"Step {step['id']}: retryPolicy.{field} {text}",
        step,
        f"retryPolicy.{field}",
    )


def _check_retry(step: Doc, out: list[ValidationIssue]) -> None:
    retry = step.get("retryPolicy")
    if retry is None:
        out.append(
            _issue(
                "MissingRetryPolicy",
                f"Step {step['id']} has no retryPolicy",
                step,
                "retryPolicy",
            )
        )
        return
    for key in _RETRY_REQUIRED:
        if key not in retry:
            out.append(_retry_issue(step, key, "is required"))
    attempts = retry.get("maxAttempts")
    if attempts is not None and not 1 <= attempts <= 10:
        out.append(_retry_issue(step, "maxAttempts", "must be 1..10"))
    coeff = retry.get("backoffCoefficient")
    if coeff is not None:
        dec = Decimal(str(coeff))
        if not 1 <= dec <= 10 or dec != dec.quantize(Decimal("0.01")):
            out.append(
                _retry_issue(
                    step, "backoffCoefficient", "must be 1..10 with at most 2 decimals"
                )
            )
    initial = maximum = None
    if "initialInterval" in retry:
        initial = _duration(
            step, "retryPolicy.initialInterval", retry["initialInterval"], out
        )
    if "maxInterval" in retry:
        maximum = _duration(step, "retryPolicy.maxInterval", retry["maxInterval"], out)
    if initial is not None and maximum is not None and maximum < initial:
        out.append(
            _retry_issue(
                step, "maxInterval", "must not be shorter than initialInterval"
            )
        )


def _check_step_completeness(step: Doc) -> list[ValidationIssue]:
    out: list[ValidationIssue] = []
    sid, kind = step["id"], step["kind"]
    _check_retry(step, out)
    timeout: int | None = None
    if "timeout" not in step:
        out.append(
            _issue("MissingTimeout", f"Step {sid} has no timeout", step, "timeout")
        )
    else:
        timeout = _duration(step, "timeout", step["timeout"], out)
    if step.get("jeopardyAfter") is not None:
        jeopardy = _duration(step, "jeopardyAfter", step["jeopardyAfter"], out)
        if jeopardy is not None and timeout is not None and jeopardy >= timeout:
            out.append(
                _issue(
                    "JeopardyNotBeforeTimeout",
                    f"Step {sid}: jeopardyAfter must be shorter than the timeout",
                    step,
                    "jeopardyAfter",
                )
            )
    for field in _REQUIRED[kind]:
        if field not in step:
            out.append(
                _issue(
                    "MissingField",
                    f"Step {sid} ({kind}) requires '{field}'",
                    step,
                    field,
                )
            )
    if kind == "callSystem":
        if "capability" in step:
            for field in ("system", "operation", "completionMode", "pollInterval"):
                if field in step:
                    out.append(
                        _issue(
                            "ConflictingTarget",
                            f"Step {sid}: '{field}' must not be declared with 'capability'",
                            step,
                            field,
                        )
                    )
        else:
            for field in ("system", "operation", "completionMode"):
                if field not in step:
                    out.append(
                        _issue(
                            "MissingField",
                            f"Step {sid} ({kind}) requires '{field}'",
                            step,
                            field,
                        )
                    )
            if step.get("completionMode") == "poll" and "pollInterval" not in step:
                out.append(
                    _issue(
                        "MissingField",
                        f"Step {sid}: pollInterval is required when completionMode is poll",
                        step,
                        "pollInterval",
                    )
                )
            if step.get("pollInterval") is not None:
                _duration(step, "pollInterval", step["pollInterval"], out)
    if kind == "timer" and "duration" in step:
        _duration(step, "duration", step["duration"], out)
    if kind == "compensation":
        for present, missing in (("system", "operation"), ("operation", "system")):
            if present in step and missing not in step:
                out.append(
                    _issue(
                        "MissingField",
                        f"Step {sid}: '{missing}' is required together with '{present}'",
                        step,
                        missing,
                    )
                )
    return out


# -- secret-shaped value scan (TM-SC-1; best effort, never echoes the value) --

_SECRET_KEY_RE = re.compile(
    r"(secret|password|passwd|pwd|token|api[-_]?key|private[-_]?key|authorization|bearer|credential)",
    re.IGNORECASE,
)
_AWS_KEY_RE = re.compile(r"^(AKIA|ASIA)[A-Z0-9]{16}$")
_BEARER_RE = re.compile(r"^Bearer\s")
_JWT_RE = re.compile(r"^eyJ[\w-]+\.[\w-]+\.[\w-]+$")
_TOKEN_CHARS_RE = re.compile(r"^[A-Za-z0-9+/_=-]{32,}$")
_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_ISO_DURATION_RE = re.compile(r"^P(?=\d|T\d)(\d+D)?(T(?=\d)(\d+H)?(\d+M)?(\d+S)?)?$")
_ENTROPY_THRESHOLD = 4.0
#: Armor header of a PEM block (assembled so this file carries no literal key marker).
_PEM_MARKER = "-" * 5 + "BEGIN "


def _entropy(text: str) -> float:
    counts = Counter(text)
    n = len(text)
    return -sum(c / n * math.log2(c / n) for c in counts.values())


def _secret_shaped_value(value: str) -> bool:
    if _AWS_KEY_RE.match(value) or _PEM_MARKER in value or _BEARER_RE.match(value):
        return True
    if _JWT_RE.match(value):
        return True
    if _UUID_RE.match(value) or _ISO_DURATION_RE.match(value):
        return False
    return bool(_TOKEN_CHARS_RE.match(value)) and _entropy(value) >= _ENTROPY_THRESHOLD


def _scan(node: object, top_field: str, step: Doc, out: list[ValidationIssue]) -> None:
    where = f"Step {step['id']}: field '{top_field}'"
    hint = "use the integration-hub registry for credentials"
    if isinstance(node, str):
        if _secret_shaped_value(node):
            out.append(
                _issue(
                    "SecretShapedValue",
                    f"{where} contains a secret-shaped value; {hint}",
                    step,
                    top_field,
                )
            )
    elif isinstance(node, dict):
        for key, value in node.items():
            if isinstance(key, str) and (
                _SECRET_KEY_RE.search(key) or _secret_shaped_value(key)
            ):
                out.append(
                    _issue(
                        "SecretShapedValue",
                        f"{where} has a secret-shaped key; {hint}",
                        step,
                        top_field,
                    )
                )
            else:
                _scan(value, top_field, step, out)
    elif isinstance(node, list):
        for item in node:
            _scan(item, top_field, step, out)


def _phase3_completeness(steps: list[Doc]) -> list[ValidationIssue]:
    out: list[ValidationIssue] = []
    for step in steps:
        out.extend(_check_step_completeness(step))
        for field, value in step.items():
            _scan(value, field, step, out)
    return out


# --------------------------------------------------------------------------
# Phase 4 — references
# --------------------------------------------------------------------------


def _phase4_references(
    steps: list[Doc], known_systems: KnownSystems
) -> list[ValidationIssue]:
    ids = {s["id"] for s in steps}
    out: list[ValidationIssue] = []
    for step in steps:
        sid = step["id"]
        for dep in step.get("dependsOn", []):
            if dep not in ids:
                out.append(
                    _issue(
                        "UnknownDependency",
                        f"Step {sid} depends on unknown step '{dep}'",
                        step,
                        "dependsOn",
                    )
                )
        system = step.get("system")
        if system is not None and not known_systems(system):
            out.append(
                _issue(
                    "UnknownSystem",
                    f"Step {sid} targets unknown system '{system}'",
                    step,
                    "system",
                )
            )
        for target in step.get("repeats", []):
            if target not in ids:
                out.append(
                    _issue(
                        "UnknownStep",
                        f"Step {sid} repeats unknown step '{target}'",
                        step,
                        "repeats",
                    )
                )
        if step["kind"] == "compensation" and step["compensates"] not in ids:
            out.append(
                _issue(
                    "UnknownStep",
                    f"Step {sid} compensates unknown step '{step['compensates']}'",
                    step,
                    "compensates",
                )
            )
    return out


# --------------------------------------------------------------------------
# Effective graph (shared by phases 5/6 and the expander)
# --------------------------------------------------------------------------


def fan_out_groups(steps: Mapping[str, Doc]) -> dict[str, list[str]]:
    """``fanOut id → member ids`` (existing, non-fanOut members, declared order)."""
    return {
        sid: [
            m
            for m in dict.fromkeys(s["repeats"])
            if m in steps and steps[m]["kind"] != "fanOut"
        ]
        for sid, s in steps.items()
        if s["kind"] == "fanOut"
    }


def leaf_members(by_id: Mapping[str, Doc], members: list[str]) -> list[str]:
    """Members no other non-compensation member depends on (compensations never leaves)."""
    group = set(members)
    depended = {
        d
        for m in members
        if by_id[m]["kind"] != "compensation"
        for d in by_id[m].get("dependsOn", [])
        if d in group
    }
    return [
        m for m in members if by_id[m]["kind"] != "compensation" and m not in depended
    ]


def effective_graph(steps: list[Doc]) -> dict[str, set[str]]:
    """``step id → ids it depends on``: authored edges plus fan-out implications.

    Every *root* member of a group depends on the ``fanOut``'s ``dependsOn``; the
    ``fanOut`` (join barrier) depends on every *leaf* member.
    """
    by_id = {s["id"]: s for s in steps}
    graph = {
        sid: set(s.get("dependsOn", [])) & by_id.keys() for sid, s in by_id.items()
    }
    for fid, members in fan_out_groups(by_id).items():
        group = set(members)
        for root in (
            m for m in members if not set(by_id[m].get("dependsOn", [])) & group
        ):
            graph[root] |= set(by_id[fid].get("dependsOn", [])) & by_id.keys()
        graph[fid] |= set(leaf_members(by_id, members))
    return graph


# --------------------------------------------------------------------------
# Phase 5 — cycles
# --------------------------------------------------------------------------


def _find_cycle(graph: Mapping[str, set[str]]) -> list[str] | None:
    """A cycle as ``[a, b, ..., a]`` (smallest id first), deterministic."""
    state: dict[str, int] = {}  # 1 = on stack, 2 = done
    for start in sorted(graph):
        if state.get(start):
            continue
        state[start] = 1
        path = [start]
        stack = [iter(sorted(graph[start]))]
        while stack:
            for nxt in stack[-1]:
                if state.get(nxt) == 1:
                    cycle = path[path.index(nxt) :]
                    pivot = cycle.index(min(cycle))
                    cycle = cycle[pivot:] + cycle[:pivot]
                    return [*cycle, cycle[0]]
                if not state.get(nxt):
                    state[nxt] = 1
                    path.append(nxt)
                    stack.append(iter(sorted(graph[nxt])))
                    break
            else:
                state[path.pop()] = 2
                stack.pop()
    return None


def _phase5_graph(steps: list[Doc]) -> list[ValidationIssue]:
    cycle = _find_cycle(effective_graph(steps))
    if cycle is None:
        return []
    by_id = {s["id"]: s for s in steps}
    return [
        _issue(
            "CyclicDependency",
            f"Cyclic dependency: {' -> '.join(cycle)}",
            by_id[cycle[0]],
            "dependsOn",
        )
    ]


# --------------------------------------------------------------------------
# Phase 6 — semantics (fan-out, compensation)
# --------------------------------------------------------------------------


def _ancestors(graph: Mapping[str, set[str]], start: str) -> set[str]:
    seen: set[str] = set()
    todo = list(graph.get(start, ()))
    while todo:
        node = todo.pop()
        if node not in seen:
            seen.add(node)
            todo.extend(graph.get(node, ()))
    return seen


def _fan_out(step: Doc, text: str, field: str) -> ValidationIssue:
    return _issue("InvalidFanOut", text, step, field)


def _group_membership(
    steps: list[Doc], by_id: Mapping[str, Doc], out: list[ValidationIssue]
) -> dict[str, str]:
    group_of: dict[str, str] = {}
    for step in steps:
        if step["kind"] != "fanOut":
            continue
        fid = step["id"]
        for target in dict.fromkeys(step["repeats"]):
            if by_id[target]["kind"] == "fanOut":
                out.append(
                    _fan_out(
                        step,
                        f"Fan-out {fid}: nested fan-out '{target}' is not allowed",
                        "repeats",
                    )
                )
            elif target in group_of:
                out.append(
                    _fan_out(
                        step,
                        f"Step '{target}' belongs to more than one fan-out group "
                        f"({group_of[target]}, {fid})",
                        "repeats",
                    )
                )
            else:
                group_of[target] = fid
    return group_of


def _fan_out_issues(
    steps: list[Doc], by_id: Mapping[str, Doc]
) -> list[ValidationIssue]:
    out: list[ValidationIssue] = []
    groups = fan_out_groups(by_id)
    group_of = _group_membership(steps, by_id, out)
    for step in steps:
        sid = step["id"]
        if step["kind"] == "fanOut":
            for dep in step.get("dependsOn", []):
                if dep in groups[sid]:
                    out.append(
                        _fan_out(
                            step,
                            f"Fan-out {sid} must not depend on its member '{dep}'",
                            "dependsOn",
                        )
                    )
        if sid in group_of:
            mine = group_of[sid]
            for dep in step.get("dependsOn", []):
                if dep == mine:
                    out.append(
                        _fan_out(
                            step,
                            f"Member {sid} must not depend on its own fan-out '{mine}'",
                            "dependsOn",
                        )
                    )
                elif dep in group_of and group_of[dep] != mine:
                    out.append(
                        _fan_out(
                            step,
                            f"Member {sid} (group {mine}) must not depend on member '{dep}' "
                            f"of group {group_of[dep]}",
                            "dependsOn",
                        )
                    )
        if step["kind"] == "compensation" and group_of.get(sid) != group_of.get(
            step["compensates"]
        ):
            out.append(
                _fan_out(
                    step,
                    f"Compensation {sid} and the step it compensates ('{step['compensates']}') "
                    "must both be inside the same fan-out group or both outside it",
                    "compensates",
                )
            )
    return out


def _compensation_issues(
    steps: list[Doc], by_id: Mapping[str, Doc]
) -> list[ValidationIssue]:
    out: list[ValidationIssue] = []
    graph = effective_graph(steps)
    compensated: dict[str, str] = {}
    for step in steps:
        sid = step["id"]
        for dep in step.get("dependsOn", []):
            if by_id[dep]["kind"] == "compensation":
                out.append(
                    _issue(
                        "DependsOnCompensation",
                        f"Step {sid} must not depend on compensation step '{dep}'",
                        step,
                        "dependsOn",
                    )
                )
        if step["kind"] != "compensation":
            continue
        target = step["compensates"]
        target_step = by_id[target]
        if target_step["kind"] in (
            "fanOut",
            "compensation",
        ) or target not in _ancestors(graph, sid):
            out.append(
                _issue(
                    "CompensationTargetNotAncestor",
                    f"Compensation {sid} must compensate a preceding step that is neither a "
                    f"fanOut nor a compensation; '{target}' is not one",
                    step,
                    "compensates",
                )
            )
            continue
        if target in compensated:
            out.append(
                _issue(
                    "DuplicateCompensation",
                    f"Step '{target}' already has compensation '{compensated[target]}'; "
                    f"'{sid}' is a second one",
                    step,
                    "compensates",
                )
            )
        compensated.setdefault(target, sid)
        if (
            step.get("ponr")
            or target_step.get("ponr")
            or any(by_id[a].get("ponr") for a in _ancestors(graph, target))
        ):
            out.append(
                _issue(
                    "CompensationOnPonr",
                    f"PONR steps cannot be compensated: '{sid}' compensates '{target}' "
                    "which is, or depends on, a PONR step",
                    step,
                    "compensates",
                )
            )
    return out


def _phase6_semantics(steps: list[Doc]) -> list[ValidationIssue]:
    by_id = {s["id"]: s for s in steps}
    return _fan_out_issues(steps, by_id) + _compensation_issues(steps, by_id)

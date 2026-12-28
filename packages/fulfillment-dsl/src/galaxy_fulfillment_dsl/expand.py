"""Pure plan-preview expander (design › Plan-preview expander, ADR-0006 #2).

``expand(document, sample)`` turns a *valid* pattern document into the ordered
list of plan items the orchestration plan builder will later create from the same
function, so a dry-run preview and a real plan cannot drift. No I/O, clock or
randomness: the same input always yields the same output.

Rules: a non-group step → item ``<id>``; a fan-out member → ``<id>@<site>`` per
site (sample order); a ``fanOut`` step → one join item ``<id>`` (``siteId`` null)
that depends on every leaf member instance (or, when the group has no leaf, on its
own rewritten ``dependsOn``). ``dependsOn`` of a member naming a member of the
*same* group stays at the same site; naming a member of another group fans in to
all of that group's sites. Compensation items carry ``role: compensate`` and
``compensates`` (same site) and never gate anything. Order is topological with
ties broken by step id, then site order.
"""

from __future__ import annotations

import heapq
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

from galaxy_fulfillment_dsl.canonical import canonical_document
from galaxy_fulfillment_dsl.validate import fan_out_groups, leaf_members

__all__ = [
    "MAX_EXPANDED_ITEMS",
    "MAX_SITES",
    "InvalidSampleError",
    "PlanItem",
    "PlanPreview",
    "Sample",
    "expand",
]

MAX_SITES = 100
MAX_EXPANDED_ITEMS = 500
_SITE_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_ATTRIBUTES = (
    "system",
    "operation",
    "completionMode",
    "capability",
    "pollInterval",
    "eventType",
    "assigneeRole",
    "taskType",
    "approverRole",
    "duration",
)


class InvalidSampleError(ValueError):
    """The dry-run sample is invalid (maps to ``400 InvalidSample``)."""


@dataclass(frozen=True)
class Sample:
    """The part of a sample order item that shapes the expansion."""

    sites: tuple[str, ...] = ()

    @classmethod
    def of(cls, sites: Iterable[str]) -> Sample:
        return cls(tuple(sites))


@dataclass(frozen=True)
class PlanItem:
    item_id: str
    step_id: str
    kind: str
    site_id: str | None
    role: str  # execute | compensate
    compensates: str | None
    depends_on: tuple[str, ...]
    ponr: bool
    timeout: str
    jeopardy_after: str | None
    retry_policy: dict[str, Any]
    attributes: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "itemId": self.item_id,
            "stepId": self.step_id,
            "kind": self.kind,
            "siteId": self.site_id,
            "role": self.role,
            "compensates": self.compensates,
            "dependsOn": list(self.depends_on),
            "ponr": self.ponr,
            "timeout": self.timeout,
            "retryPolicy": self.retry_policy,
            **self.attributes,
        }
        if self.jeopardy_after is not None:
            out["jeopardyAfter"] = self.jeopardy_after
        return out


@dataclass(frozen=True)
class PlanPreview:
    items: tuple[PlanItem, ...]

    @property
    def item_count(self) -> int:
        return len(self.items)

    def to_dict(self) -> dict[str, Any]:
        return {
            "itemCount": self.item_count,
            "items": [i.to_dict() for i in self.items],
        }


def validate_sample(sample: Sample) -> None:
    """Unique ids matching ``^[A-Za-z0-9._-]{1,64}$``, at most 100 sites."""
    if len(sample.sites) > MAX_SITES:
        raise InvalidSampleError(f"A sample may have at most {MAX_SITES} sites")
    if len(set(sample.sites)) != len(sample.sites):
        raise InvalidSampleError("Site ids must be unique")
    for site in sample.sites:
        if not isinstance(site, str) or not _SITE_RE.match(site):
            raise InvalidSampleError("Site ids must match ^[A-Za-z0-9._-]{1,64}$")


def _instance_ids(step_id: str, sites: Sequence[str] | None) -> list[str]:
    return [step_id] if sites is None else [f"{step_id}@{s}" for s in sites]


def expand(document: dict[str, Any], sample: Sample) -> PlanPreview:
    """Expand a valid pattern document for the sample (see module docstring)."""
    validate_sample(sample)
    canonical, _ = canonical_document(document)
    steps: list[dict[str, Any]] = canonical["steps"]
    by_id = {s["id"]: s for s in steps}
    groups = fan_out_groups(by_id)
    group_of = {m: f for f, members in groups.items() for m in members}
    sites = sample.sites
    if groups and not sites:
        raise InvalidSampleError(
            "The pattern fans out per site but the sample has no sites"
        )

    def rewrite(dep: str, ctx_group: str | None, site: str | None) -> list[str]:
        if dep in group_of:
            if ctx_group == group_of[dep] and site is not None:
                return [f"{dep}@{site}"]
            return _instance_ids(dep, sites)
        return [dep]

    # (item_id, step, site) for every instance, in a stable construction order.
    instances: list[tuple[str, dict[str, Any], str | None]] = []
    for step in steps:
        if step["id"] in group_of:
            instances.extend((f"{step['id']}@{s}", step, s) for s in sites)
        else:
            instances.append((step["id"], step, None))
    if len(instances) > MAX_EXPANDED_ITEMS:
        raise InvalidSampleError(f"The plan would exceed {MAX_EXPANDED_ITEMS} items")

    raw_deps: dict[str, list[str]] = {}
    for item_id, step, site in instances:
        sid = step["id"]
        ctx = group_of.get(sid)
        deps: list[str] = []
        if step["kind"] == "fanOut":
            leaves = leaf_members(by_id, groups[sid])
            if leaves:
                for leaf in leaves:
                    deps.extend(_instance_ids(leaf, sites))
            else:
                for dep in step["dependsOn"]:
                    deps.extend(rewrite(dep, None, None))
        else:
            for dep in step["dependsOn"]:
                deps.extend(rewrite(dep, ctx, site))
            if ctx is not None:
                members = set(groups[ctx])
                if not set(step["dependsOn"]) & members:  # root member
                    for dep in by_id[ctx]["dependsOn"]:
                        deps.extend(rewrite(dep, None, None))
        raw_deps[item_id] = list(dict.fromkeys(deps))

    order = _topological_order(instances, raw_deps, sites)
    position = {item_id: i for i, item_id in enumerate(order)}
    meta = {item_id: (step, site) for item_id, step, site in instances}
    items: list[PlanItem] = []
    for item_id in order:
        step, site = meta[item_id]
        is_comp = step["kind"] == "compensation"
        target = None
        if is_comp:
            target = (
                f"{step['compensates']}@{site}"
                if site is not None
                else step["compensates"]
            )
        items.append(
            PlanItem(
                item_id=item_id,
                step_id=step["id"],
                kind=step["kind"],
                site_id=site,
                role="compensate" if is_comp else "execute",
                compensates=target,
                depends_on=tuple(sorted(raw_deps[item_id], key=position.__getitem__)),
                ponr=bool(step["ponr"]),
                timeout=step["timeout"],
                jeopardy_after=step.get("jeopardyAfter"),
                retry_policy=step["retryPolicy"],
                attributes={k: step[k] for k in _ATTRIBUTES if k in step},
            )
        )
    return PlanPreview(tuple(items))


def _topological_order(
    instances: list[tuple[str, dict[str, Any], str | None]],
    deps: dict[str, list[str]],
    sites: Sequence[str],
) -> list[str]:
    """Kahn's algorithm; ready items ordered by (step id, site order)."""
    site_rank = {s: i for i, s in enumerate(sites)}
    key = {
        item_id: (step["id"], -1 if site is None else site_rank[site])
        for item_id, step, site in instances
    }
    remaining = {item_id: len(deps[item_id]) for item_id, _, _ in instances}
    dependents: dict[str, list[str]] = {item_id: [] for item_id, _, _ in instances}
    for item_id, ds in deps.items():
        for d in ds:
            dependents[d].append(item_id)
    ready = [(key[i], i) for i, n in remaining.items() if n == 0]
    heapq.heapify(ready)
    order: list[str] = []
    while ready:
        _, item_id = heapq.heappop(ready)
        order.append(item_id)
        for nxt in dependents[item_id]:
            remaining[nxt] -= 1
            if remaining[nxt] == 0:
                heapq.heappush(ready, (key[nxt], nxt))
    if len(order) != len(instances):
        raise ValueError("pattern contains a dependency cycle; validate it first")
    return order

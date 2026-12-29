"""In-memory stand-in for ``service_catalog.repository`` work functions (test-only).

The domain services call ``repository.<function>(conn, ...)`` by module attribute,
so :func:`install` swaps those functions for dict-backed equivalents with the same
signatures and error semantics. This lets the service-level scenarios run against
realistic state without a SQL engine; the SQL itself is covered by
``test_repository.py`` / ``test_guards.py``.
"""

from __future__ import annotations

import copy
import itertools
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from galaxy_common.tmf import TmfApiError, TmfErrorKind
from service_catalog_fakedb import Provider, ScriptedDB

from service_catalog import registry_repository as reg_repo
from service_catalog import repository as repo
from service_catalog.common import Doc, TransitionSink


def _conflict(message: str, reason: str = "StateConflict") -> TmfApiError:
    return TmfApiError(TmfErrorKind.STATE_CONFLICT, reason=reason, message=message)


class MemStore:
    def __init__(self) -> None:
        self.specs: dict[str, Doc] = {}
        self.patterns: dict[str, Doc] = {}
        self.dry_runs: set[tuple[str, str]] = set()
        self.rules: list[
            Doc
        ] = []  # {id, lifecycle_status, product_spec_id, version_number, targets}
        self.archetypes: dict[str, Doc] = {}  # archetype id -> row + variants
        self.modifiers: dict[str, Doc] = {}  # modifier id -> row
        self.registry_guard: dict[str, int] = {}  # guard_key -> row_version
        self.writes: list[str] = []
        self._clock = itertools.count()

    def _ts(self) -> str:
        return (
            datetime(2026, 1, 1, tzinfo=UTC) + timedelta(seconds=next(self._clock))
        ).isoformat()

    def snapshot(self) -> Any:
        return copy.deepcopy(
            (
                self.specs,
                self.patterns,
                self.dry_runs,
                self.writes,
                self.archetypes,
                self.modifiers,
                self.registry_guard,
            )
        )

    # -- specs --------------------------------------------------------------
    def load_characteristics(self, conn: Any, spec_id: str) -> list[Doc]:
        return copy.deepcopy(self.specs[spec_id]["characteristics"])

    def load_spec(
        self, conn: Any, spec_id: str, *, with_characteristics: bool = True
    ) -> Doc | None:
        spec = self.specs.get(spec_id)
        if spec is None:
            return None
        out = copy.deepcopy(spec)
        if not with_characteristics:
            out.pop("characteristics", None)
        return out

    def list_specs(
        self, conn: Any, *, offset: int, limit: int, **filters: Any
    ) -> tuple[int, list[Doc]]:
        rows = [
            s
            for s in self.specs.values()
            if all(v is None or s[k] == v for k, v in filters.items())
        ]
        rows.sort(key=lambda s: (s["created_at"], s["id"]))
        return len(rows), [copy.deepcopy(s) for s in rows[offset : offset + limit]]

    def create_spec(
        self,
        conn: Any,
        *,
        family_key: str,
        version: int | None,
        characteristics: Sequence[Doc],
        **kw: Any,
    ) -> Doc:
        versions = [
            s["version_number"]
            for s in self.specs.values()
            if s["family_key"] == family_key
        ]
        number = version if version is not None else max(versions, default=0) + 1
        if number in versions:
            raise _conflict(f"Version {number} already exists", "AlreadyProcessed")
        sid = str(uuid.uuid4())
        self.specs[sid] = {
            "id": sid,
            "family_key": family_key,
            "family_name": kw["family_name"],
            "version_number": number,
            "name": kw["name"],
            "description": kw["description"],
            "service_role": kw["service_role"],
            "lifecycle_status": "draft",
            "fulfillment_pattern_id": None,
            "row_version": 0,
            "created_at": self._ts(),
            "updated_at": self._ts(),
            "environment": kw.get("environment", "dev"),
            "valid_from": kw.get("valid_from"),
            "valid_to": kw.get("valid_to"),
            "characteristics": copy.deepcopy(list(characteristics)),
        }
        self.writes.append("create_spec")
        return copy.deepcopy(self.specs[sid])

    def update_spec_content(
        self,
        conn: Any,
        spec_id: str,
        *,
        name: str | None,
        description: str | None,
        characteristics: Sequence[Doc] | None,
    ) -> None:
        spec = self.specs[spec_id]
        spec["name"] = name if name is not None else spec["name"]
        spec["description"] = (
            description if description is not None else spec["description"]
        )
        if characteristics is not None:
            spec["characteristics"] = copy.deepcopy(list(characteristics))
        spec["row_version"] += 1
        spec["updated_at"] = self._ts()
        self.writes.append("update_spec_content")

    def set_spec_lifecycle(
        self, conn: Any, spec_id: str, *, current: str, new: str
    ) -> None:
        spec = self.specs[spec_id]
        if spec["lifecycle_status"] != current:
            raise _conflict(f"Specification is no longer {current}")
        spec["lifecycle_status"] = new
        spec["row_version"] += 1
        self.writes.append("set_spec_lifecycle")

    def delete_spec(self, conn: Any, spec_id: str) -> None:
        spec = self.specs.get(spec_id)
        if spec is None:
            raise TmfApiError(TmfErrorKind.NOT_FOUND)
        if spec["lifecycle_status"] not in ("draft", "test"):
            raise _conflict("Only draft or test versions can be deleted")
        rule = self.rule_referrer_of_spec(conn, spec_id, states=("draft", "active"))
        if rule is not None:
            raise _conflict(
                f"Specification is a target of decomposition rule {rule['id']}"
            )
        pattern = next(
            (p for p in self.patterns.values() if p["spec_id"] == spec_id), None
        )
        if pattern is not None:
            raise _conflict(f"Specification has fulfillment pattern {pattern['id']}")
        del self.specs[spec_id]
        self.writes.append("delete_spec")

    def rule_referrer_of_spec(
        self, conn: Any, spec_id: str, *, states: Sequence[str]
    ) -> Doc | None:
        for rule in self.rules:
            if rule["lifecycle_status"] in states and any(
                t["spec_id"] == spec_id for t in rule["targets"]
            ):
                return {
                    k: rule[k]
                    for k in (
                        "id",
                        "lifecycle_status",
                        "product_spec_id",
                        "version_number",
                    )
                }
        return None

    def add_rule(
        self,
        status: str,
        *spec_ids: str,
        psv: str | None = None,
        environment: str = "dev",
    ) -> str:
        rid = str(uuid.uuid4())
        self.rules.append(
            {
                "id": rid, "lifecycle_status": status, "product_spec_id": psv or str(uuid.uuid4()),
                "version_number": 1, "condition_version": "1", "condition": [], "row_version": 0,
                "created_at": self._ts(), "updated_at": self._ts(), "environment": environment,
                "targets": [
                    {"spec_id": s, "service_role": "CFS", "multiplicity": "perItem", "mappings": [], "product_link_check": "linked"}
                    for s in spec_ids
                ],
            }
        )  # fmt: skip
        return rid

    # -- rules ----------------------------------------------------------------
    def _rule(self, rule_id: str) -> Doc:
        return next(r for r in self.rules if r["id"] == rule_id)

    def load_rule(self, conn: Any, rule_id: str) -> Doc | None:
        found = next((r for r in self.rules if r["id"] == rule_id), None)
        return copy.deepcopy(found) if found else None

    def list_rules(
        self,
        conn: Any,
        *,
        offset: int,
        limit: int,
        product_spec_id: str | None = None,
        lifecycle_status: str | None = None,
        environment: str | None = None,
    ) -> tuple[int, list[Doc]]:
        rows = [
            r for r in self.rules
            if (product_spec_id is None or r["product_spec_id"] == product_spec_id)
            and (lifecycle_status is None or r["lifecycle_status"] == lifecycle_status)
            and (environment is None or (r.get("environment") or "dev") == environment)
        ]  # fmt: skip
        return len(rows), [copy.deepcopy(r) for r in rows[offset : offset + limit]]

    def create_rule(
        self,
        conn: Any,
        *,
        product_spec_id: str,
        version: int | None,
        condition_version: str,
        condition: Any,
        targets: Sequence[Doc],
        environment: str = "dev",
    ) -> Doc:
        versions = [
            r["version_number"]
            for r in self.rules
            if r["product_spec_id"] == product_spec_id
            and (r.get("environment") or "dev") == environment
        ]
        number = version if version is not None else max(versions, default=0) + 1
        if number in versions:
            raise _conflict("Rule version already exists", "AlreadyProcessed")
        rid = self.add_rule("draft", psv=product_spec_id, environment=environment)
        rule = self._rule(rid)
        rule.update(
            version_number=number,
            condition=copy.deepcopy(condition),
            targets=copy.deepcopy(list(targets)),
        )
        self.writes.append("create_rule")
        return copy.deepcopy(rule)

    def update_rule_content(
        self,
        conn: Any,
        rule_id: str,
        *,
        condition: Any | None,
        targets: Sequence[Doc] | None,
    ) -> None:
        rule = self._rule(rule_id)
        if rule["lifecycle_status"] != "draft":
            raise _conflict("Only draft rules can be edited")
        if condition is not None:
            rule["condition"] = copy.deepcopy(condition)
        if targets is not None:
            rule["targets"] = copy.deepcopy(list(targets))
        self.writes.append("update_rule_content")

    def delete_rule(self, conn: Any, rule_id: str) -> None:
        rule = next((r for r in self.rules if r["id"] == rule_id), None)
        if rule is None:
            raise TmfApiError(TmfErrorKind.NOT_FOUND)
        if rule["lifecycle_status"] != "draft":
            raise _conflict("Only draft rules can be deleted")
        self.rules.remove(rule)
        self.writes.append("delete_rule")

    def activate_rule(
        self,
        conn: Any,
        rule_id: str,
        product_spec_id: str,
        target_spec_ids: Sequence[str],
        environment: str = "dev",
    ) -> str | None:
        for sid in dict.fromkeys(target_spec_ids):
            if self.specs.get(sid, {}).get("lifecycle_status") != "active":
                raise TmfApiError(
                    TmfErrorKind.VALIDATION,
                    reason="ReferenceNotActive",
                    message="target not active",
                )
            self.specs[sid]["row_version"] += 1
        rule = self._rule(rule_id)
        if rule["lifecycle_status"] != "draft":
            raise _conflict("Only draft rules can be activated")
        # The head is keyed (product_spec_id, environment): the predecessor is
        # the active rule in the SAME environment.
        predecessor = next(
            (
                r
                for r in self.rules
                if r["product_spec_id"] == product_spec_id
                and r["lifecycle_status"] == "active"
                and (r.get("environment") or "dev") == environment
            ),
            None,
        )
        if predecessor is not None:
            predecessor["lifecycle_status"] = "retired"
        rule["lifecycle_status"] = "active"
        self.writes.append("activate_rule")
        return str(predecessor["id"]) if predecessor else None

    def retire_rule(
        self, conn: Any, rule_id: str, product_spec_id: str, environment: str = "dev"
    ) -> None:
        rule = self._rule(rule_id)
        if rule["lifecycle_status"] != "active":
            raise _conflict("Only active rules can be retired")
        rule["lifecycle_status"] = "retired"
        self.writes.append("retire_rule")

    def find_active_rule(self, conn: Any, product_spec_id: str) -> Doc | None:
        # The decomposition-head resolution: the highest-environment active rule
        # (prod > test > dev), highest version as the tiebreak.
        candidates = [
            r
            for r in self.rules
            if r["product_spec_id"] == product_spec_id
            and r["lifecycle_status"] == "active"
        ]
        if not candidates:
            return None
        rank = {"prod": 3, "test": 2}
        found = max(
            candidates,
            key=lambda r: (
                rank.get(r.get("environment") or "dev", 1),
                r["version_number"],
            ),
        )
        return copy.deepcopy(found)

    # -- patterns -----------------------------------------------------------
    def load_pattern(self, conn: Any, pattern_id: str) -> Doc | None:
        pattern = self.patterns.get(pattern_id)
        return copy.deepcopy(pattern) if pattern else None

    def list_patterns(
        self,
        conn: Any,
        *,
        offset: int,
        limit: int,
        spec_id: str | None = None,
        lifecycle_status: str | None = None,
    ) -> tuple[int, list[Doc]]:
        rows = [
            p
            for p in self.patterns.values()
            if (spec_id is None or p["spec_id"] == spec_id)
            and (lifecycle_status is None or p["lifecycle_status"] == lifecycle_status)
        ]
        rows.sort(key=lambda p: (p["created_at"], p["id"]))
        return len(rows), [copy.deepcopy(p) for p in rows[offset : offset + limit]]

    def create_pattern(
        self,
        conn: Any,
        *,
        spec_id: str,
        name: str | None,
        description: str | None,
        dsl_version: str,
        step_count: int,
        content: Doc,
        content_sha256: str,
    ) -> Doc:
        spec = self.specs.get(spec_id)
        if spec is None:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="UnknownReference",
                message="Service specification not found",
            )
        if spec["lifecycle_status"] == "retired":
            raise _conflict("Service specification is retired")
        number = (
            max(
                (
                    p["version_number"]
                    for p in self.patterns.values()
                    if p["spec_id"] == spec_id
                ),
                default=0,
            )
            + 1
        )
        pid = str(uuid.uuid4())
        self.patterns[pid] = {
            "id": pid, "spec_id": spec_id, "version_number": number, "name": name,
            "description": description, "lifecycle_status": "draft", "dsl_version": dsl_version,
            "step_count": step_count, "content": copy.deepcopy(content),
            "content_sha256": content_sha256, "row_version": 0,
            "created_at": self._ts(), "updated_at": self._ts(),
        }  # fmt: skip
        spec["row_version"] += 1
        self.writes.append("create_pattern")
        return copy.deepcopy(self.patterns[pid])

    def update_pattern_content(
        self,
        conn: Any,
        pattern_id: str,
        *,
        name: str | None,
        description: str | None,
        content: Doc | None,
        dsl_version: str | None = None,
        step_count: int | None = None,
        content_sha256: str | None = None,
    ) -> None:
        p = self.patterns[pattern_id]
        p["name"] = name if name is not None else p["name"]
        p["description"] = description if description is not None else p["description"]
        if content is not None:
            p.update(
                content=copy.deepcopy(content),
                dsl_version=dsl_version,
                step_count=step_count,
                content_sha256=content_sha256,
            )
        p["row_version"] += 1
        self.writes.append("update_pattern_content")

    def set_pattern_lifecycle(
        self, conn: Any, pattern_id: str, *, current: str, new: str
    ) -> None:
        p = self.patterns[pattern_id]
        if p["lifecycle_status"] != current:
            raise _conflict(f"Pattern is no longer {current}")
        p["lifecycle_status"] = new
        p["row_version"] += 1
        self.writes.append("set_pattern_lifecycle")

    def pattern_referrer(self, conn: Any, pattern_id: str) -> str | None:
        return next(
            (
                s["id"]
                for s in self.specs.values()
                if s["fulfillment_pattern_id"] == pattern_id
            ),
            None,
        )

    def delete_pattern(self, conn: Any, pattern_id: str) -> None:
        p = self.patterns.get(pattern_id)
        if p is None:
            raise TmfApiError(TmfErrorKind.NOT_FOUND)
        if p["lifecycle_status"] not in ("draft", "test"):
            raise _conflict("Only draft or test patterns can be deleted")
        if self.pattern_referrer(conn, pattern_id):
            raise _conflict("Pattern is referenced")
        self.dry_runs = {d for d in self.dry_runs if d[0] != pattern_id}
        del self.patterns[pattern_id]
        self.writes.append("delete_pattern")

    def attach_pattern(self, conn: Any, spec_id: str, pattern_id: str) -> None:
        spec, pattern = self.specs.get(spec_id), self.patterns.get(pattern_id)
        if spec is None:
            raise TmfApiError(TmfErrorKind.NOT_FOUND)
        if pattern is None:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="UnknownReference",
                message="pattern not found",
            )
        if pattern["spec_id"] != spec_id:
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidPatternReference",
                message=(
                    f"Pattern {pattern_id} belongs to service specification "
                    f"{pattern['spec_id']}, not {spec_id}"
                ),
            )
        if pattern["lifecycle_status"] != "published":
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidPatternReference",
                message=f"Pattern {pattern_id} is {pattern['lifecycle_status']}, not published",
            )
        if spec["lifecycle_status"] != "active":
            raise _conflict("Specification is not active")
        pattern["row_version"] += 1
        spec["fulfillment_pattern_id"] = pattern_id
        self.writes.append("attach_pattern")

    def detach_pattern(self, conn: Any, spec_id: str) -> None:
        spec = self.specs[spec_id]
        if spec["lifecycle_status"] != "active":
            raise _conflict("Specification is not active")
        spec["fulfillment_pattern_id"] = None
        self.writes.append("detach_pattern")

    def has_dry_run(self, conn: Any, pattern_id: str, sha: str) -> bool:
        return (pattern_id, sha) in self.dry_runs

    def record_dry_run(
        self, conn: Any, pattern_id: str, sha: str, created_by: str
    ) -> None:
        self.dry_runs.add((pattern_id, sha))
        self.writes.append("record_dry_run")

    # -- registry: archetypes, variants, modifiers and the shared guard row --
    def upsert_registry_guard(self, conn: Any, guard_key: str) -> None:
        self.registry_guard[guard_key] = self.registry_guard.get(guard_key, 0) + 1
        self.writes.append("upsert_registry_guard")

    def _ordered_archetypes(self) -> list[Doc]:
        return sorted(
            self.archetypes.values(),
            key=lambda archetype: (archetype["created_at"], archetype["id"]),
        )

    def _variant_docs(self, archetype_id: str, variants: Sequence[Doc]) -> list[Doc]:
        return [
            {
                "id": str(uuid.uuid4()),
                "archetype_id": archetype_id,
                "position": position,
                "pattern_id": str(variant["pattern_id"]),
                "ponr_milestone_override": variant.get("ponr_milestone_override"),
                "condition": copy.deepcopy(list(variant.get("condition") or [])),
            }
            for position, variant in enumerate(variants)
        ]

    def load_archetype(self, conn: Any, archetype_id: str) -> Doc | None:
        archetype = self.archetypes.get(archetype_id)
        return copy.deepcopy(archetype) if archetype else None

    def load_archetype_by_code(self, conn: Any, code: str) -> Doc | None:
        found = next((a for a in self.archetypes.values() if a["code"] == code), None)
        return copy.deepcopy(found) if found else None

    def list_archetypes(
        self,
        conn: Any,
        *,
        status: str | None = None,
        code: str | None = None,
        offset: int,
        limit: int,
    ) -> tuple[int, list[Doc]]:
        rows = [
            a
            for a in self.archetypes.values()
            if (status is None or a["status"] == status)
            and (code is None or a["code"] == code)
        ]
        rows.sort(key=lambda a: (a["created_at"], a["id"]))
        return len(rows), [copy.deepcopy(a) for a in rows[offset : offset + limit]]

    def insert_archetype(
        self,
        conn: Any,
        *,
        archetype_id: str,
        code: str,
        name: str,
        description: str | None,
        pattern_id: str,
        ponr_milestone: str,
        applicable_modifiers: Sequence[str],
        created_by: str,
        variants: Sequence[Doc] = (),
    ) -> Doc:
        if any(a["code"] == code for a in self.archetypes.values()):
            raise _conflict(f"Archetype with code '{code}' already exists")
        now = self._ts()
        archetype: Doc = {
            "id": archetype_id,
            "code": code,
            "name": name,
            "description": description,
            "status": "active",
            "pattern_id": pattern_id,
            "ponr_milestone": ponr_milestone,
            "applicable_modifiers": list(applicable_modifiers),
            "created_by": created_by,
            "created_at": now,
            "updated_at": now,
            "variants": self._variant_docs(archetype_id, variants),
        }
        self.archetypes[archetype_id] = archetype
        self.writes.append("insert_archetype")
        return copy.deepcopy(archetype)

    def update_archetype_content(
        self,
        conn: Any,
        archetype_id: str,
        *,
        name: str,
        description: str | None,
        pattern_id: str,
        ponr_milestone: str,
        applicable_modifiers: Sequence[str],
    ) -> None:
        archetype = self.archetypes[archetype_id]
        archetype.update(
            name=name,
            description=description,
            pattern_id=pattern_id,
            ponr_milestone=ponr_milestone,
            applicable_modifiers=list(applicable_modifiers),
            updated_at=self._ts(),
        )
        self.writes.append("update_archetype_content")

    def retire_archetype(self, conn: Any, archetype_id: str) -> int:
        archetype = self.archetypes.get(archetype_id)
        if archetype is None or archetype["status"] != "active":
            return 0
        archetype["status"] = "retired"
        archetype["updated_at"] = self._ts()
        self.writes.append("retire_archetype")
        return 1

    def replace_archetype_variants(
        self, conn: Any, archetype_id: str, variants: Sequence[Doc]
    ) -> None:
        self.archetypes[archetype_id]["variants"] = self._variant_docs(
            archetype_id, variants
        )
        self.writes.append("replace_archetype_variants")

    def load_modifier(self, conn: Any, modifier_id: str) -> Doc | None:
        modifier = self.modifiers.get(modifier_id)
        return copy.deepcopy(modifier) if modifier else None

    def load_modifier_by_code(self, conn: Any, code: str) -> Doc | None:
        found = next((m for m in self.modifiers.values() if m["code"] == code), None)
        return copy.deepcopy(found) if found else None

    def list_modifiers(
        self,
        conn: Any,
        *,
        status: str | None = None,
        code: str | None = None,
        offset: int,
        limit: int,
    ) -> tuple[int, list[Doc]]:
        rows = [
            m
            for m in self.modifiers.values()
            if (status is None or m["status"] == status)
            and (code is None or m["code"] == code)
        ]
        rows.sort(key=lambda m: (m["created_at"], m["id"]))
        return len(rows), [copy.deepcopy(m) for m in rows[offset : offset + limit]]

    def insert_modifier(
        self,
        conn: Any,
        *,
        modifier_id: str,
        code: str,
        name: str,
        description: str | None,
        effect: str,
        value_type: str,
        minimum: int | None,
        maximum: int | None,
        allowed_values: Sequence[str],
        created_by: str,
    ) -> Doc:
        if any(m["code"] == code for m in self.modifiers.values()):
            raise _conflict(f"Modifier with code '{code}' already exists")
        now = self._ts()
        modifier: Doc = {
            "id": modifier_id,
            "code": code,
            "name": name,
            "description": description,
            "effect": effect,
            "value_type": value_type,
            "minimum": minimum,
            "maximum": maximum,
            "allowed_values": list(allowed_values),
            "status": "active",
            "created_by": created_by,
            "created_at": now,
            "updated_at": now,
        }
        self.modifiers[modifier_id] = modifier
        self.writes.append("insert_modifier")
        return copy.deepcopy(modifier)

    def update_modifier_content(
        self,
        conn: Any,
        modifier_id: str,
        *,
        name: str,
        description: str | None,
        effect: str,
        minimum: int | None,
        maximum: int | None,
        allowed_values: Sequence[str],
    ) -> None:
        modifier = self.modifiers[modifier_id]
        modifier.update(
            name=name,
            description=description,
            effect=effect,
            minimum=minimum,
            maximum=maximum,
            allowed_values=list(allowed_values),
            updated_at=self._ts(),
        )
        self.writes.append("update_modifier_content")

    def retire_modifier(self, conn: Any, modifier_id: str) -> int:
        modifier = self.modifiers.get(modifier_id)
        if modifier is None or modifier["status"] != "active":
            return 0
        modifier["status"] = "retired"
        modifier["updated_at"] = self._ts()
        self.writes.append("retire_modifier")
        return 1

    def archetype_referrer_for_pattern(self, conn: Any, pattern_id: str) -> Doc | None:
        for archetype in self._ordered_archetypes():
            if archetype["pattern_id"] == pattern_id:
                return {
                    "id": archetype["id"],
                    "code": archetype["code"],
                    "status": archetype["status"],
                    "reference": "base",
                }
        for archetype in self._ordered_archetypes():
            for variant in sorted(archetype["variants"], key=lambda v: v["position"]):
                if variant["pattern_id"] == pattern_id:
                    return {
                        "id": archetype["id"],
                        "code": archetype["code"],
                        "status": archetype["status"],
                        "reference": "variant",
                    }
        return None

    def active_archetype_pattern_refs(
        self, conn: Any, *, exclude_archetype_id: str | None = None
    ) -> list[Doc]:
        active = [a for a in self._ordered_archetypes() if a["status"] == "active"]
        refs: list[Doc] = []
        for archetype in active:
            if archetype["id"] == exclude_archetype_id:
                continue
            refs.append(
                {
                    "archetype_id": archetype["id"],
                    "code": archetype["code"],
                    "pattern_id": archetype["pattern_id"],
                    "reference": "base",
                }
            )
        for archetype in active:
            if archetype["id"] == exclude_archetype_id:
                continue
            for variant in sorted(archetype["variants"], key=lambda v: v["position"]):
                refs.append(
                    {
                        "archetype_id": archetype["id"],
                        "code": archetype["code"],
                        "pattern_id": variant["pattern_id"],
                        "reference": "variant",
                    }
                )
        return refs

    def active_archetypes_applying_modifier(
        self, conn: Any, modifier_code: str
    ) -> list[Doc]:
        found: list[Doc] = []
        for archetype in self._ordered_archetypes():
            if archetype["status"] != "active":
                continue
            if modifier_code in archetype["applicable_modifiers"]:
                found.append({"id": archetype["id"], "code": archetype["code"]})
        return found

    def active_archetype_conditions_for_modifier(
        self, conn: Any, modifier_code: str
    ) -> list[Doc]:
        found: list[Doc] = []
        for archetype in self._ordered_archetypes():
            if archetype["status"] != "active":
                continue
            for variant in sorted(archetype["variants"], key=lambda v: v["position"]):
                for pair in variant["condition"]:
                    if isinstance(pair, dict) and pair.get("modifier") == modifier_code:
                        found.append(
                            {
                                "archetype_id": archetype["id"],
                                "code": archetype["code"],
                                "modifier": modifier_code,
                                "value": pair.get("value"),
                            }
                        )
        return found


_PATCHED = (
    "load_characteristics", "load_spec", "list_specs", "create_spec", "update_spec_content",
    "set_spec_lifecycle", "delete_spec", "rule_referrer_of_spec", "load_pattern",
    "list_patterns", "create_pattern", "update_pattern_content", "set_pattern_lifecycle",
    "pattern_referrer", "delete_pattern", "attach_pattern", "detach_pattern",
    "has_dry_run", "record_dry_run", "load_rule", "list_rules", "create_rule",
    "update_rule_content", "delete_rule", "activate_rule", "retire_rule", "find_active_rule",
)  # fmt: skip

_REGISTRY_PATCHED = (
    "upsert_registry_guard", "load_archetype", "load_archetype_by_code",
    "list_archetypes", "insert_archetype", "update_archetype_content",
    "retire_archetype", "replace_archetype_variants", "load_modifier",
    "load_modifier_by_code", "list_modifiers", "insert_modifier",
    "update_modifier_content", "retire_modifier", "archetype_referrer_for_pattern",
    "active_archetype_pattern_refs", "active_archetypes_applying_modifier",
    "active_archetype_conditions_for_modifier",
)  # fmt: skip


def install(
    monkeypatch: pytest.MonkeyPatch, store: MemStore, db: ScriptedDB | None = None
) -> repo.Repository:
    """Patch the repository and registry work functions, returning a real
    ``Repository`` on a stub DB."""
    for name in _PATCHED:
        monkeypatch.setattr(repo, name, getattr(store, name))
    for name in _REGISTRY_PATCHED:
        monkeypatch.setattr(reg_repo, name, getattr(store, name))
    return repo.Repository(Provider(db or ScriptedDB()), sleep=lambda _: None)


class RecordingSink(TransitionSink):
    def __init__(self) -> None:
        self.events: list[tuple[str, str, str, str]] = []

    def spec_transition(self, conn: Any, spec: Doc, previous: str) -> None:
        self.events.append(("spec", spec["id"], previous, spec["lifecycle_status"]))

    def pattern_transition(self, conn: Any, pattern: Doc, previous: str) -> None:
        self.events.append(
            ("pattern", pattern["id"], previous, pattern["lifecycle_status"])
        )

    def rule_transition(self, conn: Any, rule: Doc, previous: str) -> None:
        self.events.append(("rule", rule["id"], previous, rule["lifecycle_status"]))

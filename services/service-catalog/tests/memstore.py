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
from fakedb import Provider, ScriptedDB
from galaxy_common.tmf import TmfApiError, TmfErrorKind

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
        self.writes: list[str] = []
        self._clock = itertools.count()

    def _ts(self) -> str:
        return (
            datetime(2026, 1, 1, tzinfo=UTC) + timedelta(seconds=next(self._clock))
        ).isoformat()

    def snapshot(self) -> Any:
        return copy.deepcopy((self.specs, self.patterns, self.dry_runs, self.writes))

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
            if rule["lifecycle_status"] in states and spec_id in rule["targets"]:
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

    def add_rule(self, status: str, *targets: str) -> str:
        rid = str(uuid.uuid4())
        self.rules.append(
            {
                "id": rid,
                "lifecycle_status": status,
                "product_spec_id": str(uuid.uuid4()),
                "version_number": 1,
                "targets": list(targets),
            }
        )
        return rid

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
        if pattern["spec_id"] != spec_id or pattern["lifecycle_status"] != "published":
            raise TmfApiError(
                TmfErrorKind.VALIDATION,
                reason="InvalidPatternReference",
                message="not attachable",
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


_PATCHED = (
    "load_characteristics", "load_spec", "list_specs", "create_spec", "update_spec_content",
    "set_spec_lifecycle", "delete_spec", "rule_referrer_of_spec", "load_pattern",
    "list_patterns", "create_pattern", "update_pattern_content", "set_pattern_lifecycle",
    "pattern_referrer", "delete_pattern", "attach_pattern", "detach_pattern",
    "has_dry_run", "record_dry_run",
)  # fmt: skip


def install(monkeypatch: pytest.MonkeyPatch, store: MemStore) -> repo.Repository:
    """Patch the repository work functions and return a real ``Repository`` on a stub DB."""
    for name in _PATCHED:
        monkeypatch.setattr(repo, name, getattr(store, name))
    return repo.Repository(Provider(ScriptedDB()), sleep=lambda _: None)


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

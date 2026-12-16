"""The ``VendorProfile`` — everything that differs between the two voices
(design §4 — task 6.1).

The shared engine (``fulfillment_core``) is parameterized by this profile:
resource names, paths, the status vocabulary, the id prefix, the in-flight
failure error code and the seeded work-type catalog. The profile is
**validated at import** (the shells build it at module load): every
work-type progression starts ``pending``, ends terminal and stays inside
the vocabulary; step durations align with the progression.
"""

from __future__ import annotations

from dataclasses import dataclass, field

__all__ = ["TERMINAL_STATUSES", "VendorProfile", "WorkTypeDef"]

#: The statuses that end a work (both vocabularies share these terminals).
TERMINAL_STATUSES: frozenset[str] = frozenset({"completed", "failed", "cancelled"})


@dataclass(frozen=True)
class WorkTypeDef:
    """One seeded work type (``WORKTYPE#`` item — data, not code)."""

    name: str
    kind: str  # activate | terminate | amend
    service_category: str
    status_progression: tuple[str, ...]
    step_durations_ms: tuple[int, ...]
    description: str


@dataclass(frozen=True)
class VendorProfile:
    """The per-simulator parameterization (design §4)."""

    system_id: str  # cosmos | oso (the assumed registry id)
    resource_name: str  # workOrder | provisioningJob
    collection_key: str  # workOrders | provisioningJobs
    cancel_collection_key: str  # workOrderCancellations | provisioningJobCancellations
    id_prefix: str  # wo- | pj-
    status_vocabulary: tuple[str, ...]
    failure_error_code: str  # FULFILLMENT_FAILED | PROVISIONING_FAILED
    work_types: tuple[WorkTypeDef, ...] = field(default_factory=tuple)

    # -- derived paths (the two surfaces are disjoint: /v1/* vs /_sim/<sys>/*)

    @property
    def accept_path(self) -> str:
        return f"/v1/{self.collection_key}"

    @property
    def status_path(self) -> str:
        return f"/v1/{self.collection_key}/{{id}}"

    @property
    def cancel_path(self) -> str:
        return f"/v1/{self.cancel_collection_key}"

    @property
    def control_base(self) -> str:
        return f"/_sim/{self.system_id}"

    @property
    def external_ref_field(self) -> str:
        """The work resource's root external-ref field (the hub's
        ``externalRefPath`` ``$.workOrderId`` / ``$.provisioningJobId``)."""
        return f"{self.resource_name}Id"

    @property
    def collection_body_key(self) -> str:
        """The listing body's collection key (``workOrders``/``provisioningJobs``)."""
        return self.collection_key

    def work_type(self, name: str) -> WorkTypeDef | None:
        for definition in self.work_types:
            if definition.name == name:
                return definition
        return None

    def validate(self) -> None:
        """Raise ``ValueError`` when the profile is inconsistent (import-time
        guard — design §4: every progression starts ``pending``, ends
        terminal, stays inside the vocabulary)."""
        if not self.system_id or not self.id_prefix:
            raise ValueError("profile requires system_id and id_prefix")
        vocabulary = set(self.status_vocabulary)
        if "pending" not in vocabulary or not TERMINAL_STATUSES <= vocabulary:
            raise ValueError(
                "vocabulary must contain pending and all terminal statuses"
            )
        if not self.work_types:
            raise ValueError("profile requires a seeded work-type catalog")
        seen: set[str] = set()
        for definition in self.work_types:
            if definition.name in seen:
                raise ValueError(f"duplicate work type {definition.name}")
            seen.add(definition.name)
            progression = definition.status_progression
            if len(progression) < 2:
                raise ValueError(
                    f"work type {definition.name}: progression needs >= 2 states"
                )
            if progression[0] != "pending":
                raise ValueError(
                    f"work type {definition.name}: progression must start pending"
                )
            if progression[-1] not in TERMINAL_STATUSES:
                raise ValueError(
                    f"work type {definition.name}: progression must end terminal"
                )
            unknown = set(progression) - vocabulary
            if unknown:
                raise ValueError(
                    f"work type {definition.name}: statuses outside the vocabulary: {sorted(unknown)}"
                )
            if len(definition.step_durations_ms) != len(progression):
                raise ValueError(
                    f"work type {definition.name}: stepDurationsMs must align with the progression"
                )
            if any(duration < 0 for duration in definition.step_durations_ms):
                raise ValueError(f"work type {definition.name}: negative step duration")

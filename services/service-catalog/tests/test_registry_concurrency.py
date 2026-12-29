"""Threat-model V-1 (F-1) registry concurrency tests (task 5.10).

The registry's local cross-row invariants — a fulfillment pattern reserved by
one active archetype, archetypes referencing only published patterns, active
modifiers and allowed variant values — are serialized by the shared
``service_catalog_registry_guard`` row upserted first inside every
archetype/modifier write transaction and the ``published -> retired``
fulfillment-pattern transaction (design › Concurrency; Workflow E; ADR-0034
decision 8). Every transaction body re-validates against a fresh snapshot on
an OCC retry, so the loser of a concurrent write returns a clean 400/409
naming the winner and stores nothing.

All six cases of the design › Test design hooks › Concurrency and guard-row
tests entry are covered:

- (a) two concurrent ``POST /archetype`` over one published pattern (different
  codes) → one ``201`` and one ``400`` naming the other archetype;
- (b) ``PATCH /fulfillmentPattern`` ``published -> retired`` interleaved with
  archetype create → one wins, the other ``409`` naming the archetype or
  ``400`` naming the retired pattern (both directions);
- (c) modifier retirement and modifier ``allowedValues`` edit interleaved with
  archetype create/edit adding the modifier/value → one wins, the other
  ``409``/``400`` naming the archetype or modifier (both directions, create
  and edit);
- (d) mutation check: suppressing the guard-row upsert makes the invariant
  test fail (two active archetypes on one pattern);
- (e) post-scenario invariant reads assert no violated invariant (called in
  every scenario);
- (f) OCC conflict on every attempt → ``503 ServiceUnavailable`` with no
  outbox row.

The real handlers run through ``tmf_handler`` (auth, Cedar, idempotency) over
:class:`concurrentdb.ConcurrentDB` (snapshot isolation, commit-time OCC
``40001``, named interleave points, guard-write suppression) with a fake
product-catalog peer and publisher — deterministic, no threads and no sleeps
(beyond the library's zero-delay OCC backoff).
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from typing import Any

import pytest
from concurrentdb import ConcurrentDB, ConcurrentProvider
from galaxy_common import auth as auth_module
from galaxy_common.auth import Caller
from galaxy_common.policy import IsAuthorizedResult
from galaxy_common.testing import make_api_event
from service_catalog_principals import SERVICE_DESIGNER

from service_catalog import archetypes, deps, modifiers, pattern_handlers
from service_catalog.product_catalog_client import ProductSpecView

BASE = "/tmf-api/serviceCatalogManagement/v5"

P_MAIN = "33333333-3333-3333-3333-333333333333"  # published, PONR "Delivery confirmed"
P_VARIANT = "44444444-4444-4444-4444-444444444444"  # PONR "Construction complete"
SPEC_ID = "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee"

#: The guard-row upsert fragment: fires the interleave hook at the first
#: statement of every registry write / pattern retirement transaction.
_GUARD_FRAGMENT = "service_catalog_registry_guard"

type Outcome = tuple[int, Any]


def _now() -> datetime:
    return datetime.now(UTC)


class FakeVP:
    """Scripted Verified Permissions client; records decisions."""

    def __init__(self, decision: str = "ALLOW") -> None:
        self.decision = decision
        self.calls: list[dict[str, Any]] = []

    def is_authorized(
        self,
        *,
        policy_store_id: str,
        principal: dict[str, Any],
        action: dict[str, Any],
        resource: dict[str, Any],
        context: dict[str, Any],
        entities: list[dict[str, Any]] | None,
    ) -> IsAuthorizedResult:
        self.calls.append({"principal": principal, "action": action})
        return IsAuthorizedResult(decision=self.decision)


class FakePublisher:
    """Collects published envelopes (the event leg)."""

    def __init__(self) -> None:
        self.published: list[dict[str, Any]] = []

    def publish(self, envelope: dict[str, Any]) -> None:
        self.published.append(envelope)


class FakeCatalog:
    """The product-catalog guard read: no active declarations in these tests."""

    def __init__(self, views: Sequence[ProductSpecView] = ()) -> None:
        self.views = tuple(views)
        self.calls: list[dict[str, Any]] = []

    def get_product_spec(
        self,
        spec_id: str,
        *,
        authorization: str,
        correlation_id: str | None = None,
        traceparent: str | None = None,
    ) -> ProductSpecView:
        raise AssertionError("registry tests use only the collection guard read")

    def list_active_product_specs(
        self,
        *,
        archetype: str | None,
        authorization: str,
        correlation_id: str | None = None,
        traceparent: str | None = None,
    ) -> tuple[ProductSpecView, ...]:
        self.calls.append({"archetype": archetype, "authorization": authorization})
        return self.views


class RegistryEnv:
    """The real handler stack over ConcurrentDB with fake AWS seams."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.db = ConcurrentDB()
        self.provider = ConcurrentProvider(self.db)
        self.vp = FakeVP()
        self.publisher = FakePublisher()
        self.catalog = FakeCatalog()
        self.modifier_ids: dict[str, str] = {}
        monkeypatch.setenv("GALAXY_OCC_BASE_DELAY_MS", "0")
        monkeypatch.setenv("GALAXY_OCC_MAX_DELAY_MS", "0")
        monkeypatch.setattr("galaxy_common.handler.authenticate", self._authenticate)
        deps.set_provider(self.provider)
        deps.set_vp_client(self.vp)
        deps.set_publisher(self.publisher)
        deps.set_catalog(self.catalog)
        self._seed_patterns()
        self._seed_modifiers()

    # -- auth --------------------------------------------------------------
    def _authenticate(self, event: Any, config: Any) -> Caller:
        auth_module._current_caller.set(SERVICE_DESIGNER)
        return SERVICE_DESIGNER

    # -- seeding -----------------------------------------------------------
    def _seed_pattern(self, pattern_id: str, ponr_name: str) -> None:
        now = _now()
        steps = [
            {"id": "prepare", "kind": "callSystem", "ponr": False},
            {"id": "complete", "kind": "callSystem", "name": ponr_name, "ponr": True},
        ]
        self.db.seed(
            "service_catalog_pattern",
            pattern_id,
            {
                "id": pattern_id,
                "spec_id": SPEC_ID,
                "version_number": 1,
                "name": "Pattern",
                "description": None,
                "lifecycle_status": "published",
                "dsl_version": "1.0",
                "step_count": len(steps),
                "content": {"dslVersion": "1.0", "steps": steps},
                "content_sha256": "a" * 64,
                "row_version": 0,
                "created_at": now,
                "updated_at": now,
            },
        )

    def _seed_patterns(self) -> None:
        self._seed_pattern(P_MAIN, "Delivery confirmed")
        self._seed_pattern(P_VARIANT, "Construction complete")

    def _seed_modifier(
        self,
        code: str,
        *,
        allowed_values: Sequence[str],
        value_type: str = "enumerated",
        minimum: int | None = None,
        maximum: int | None = None,
    ) -> str:
        modifier_id = str(uuid.uuid5(uuid.NAMESPACE_DNS, f"registry-modifier.{code}"))
        now = _now()
        self.db.seed(
            "service_catalog_modifier",
            modifier_id,
            {
                "id": modifier_id,
                "code": code,
                "name": code,
                "description": None,
                "effect": f"Effect of {code}",
                "value_type": value_type,
                "minimum": minimum,
                "maximum": maximum,
                "allowed_values": list(allowed_values),
                "status": "active",
                "created_by": "seed",
                "created_at": now,
                "updated_at": now,
            },
        )
        self.modifier_ids[code] = modifier_id
        return modifier_id

    def _seed_modifiers(self) -> None:
        self._seed_modifier(
            "install", allowed_values=["self", "pro", "takeover", "none"]
        )
        self._seed_modifier("billingModel", allowed_values=["flatRecurring", "tiered"])

    def seed_archetype(
        self,
        code: str,
        *,
        applicable_modifiers: Sequence[str] = ("install",),
        pattern_id: str = P_MAIN,
        ponr_milestone: str = "Delivery confirmed",
        status: str = "active",
    ) -> str:
        archetype_id = str(uuid.uuid4())
        now = _now()
        self.db.seed(
            "service_catalog_archetype",
            archetype_id,
            {
                "id": archetype_id,
                "code": code,
                "name": code,
                "description": None,
                "status": status,
                "pattern_id": pattern_id,
                "ponr_milestone": ponr_milestone,
                "applicable_modifiers": list(applicable_modifiers),
                "created_by": "seed",
                "created_at": now,
                "updated_at": now,
            },
        )
        return archetype_id

    def modifier_id(self, code: str) -> str:
        return self.modifier_ids[code]

    # -- calls -------------------------------------------------------------
    def _call(
        self,
        handler: Callable[[dict[str, Any], Any], dict[str, Any]],
        method: str,
        path: str,
        body: Any = None,
        headers: dict[str, str] | None = None,
    ) -> Outcome:
        event = make_api_event(
            method=method, path=path, headers=headers or {}, body=body
        )
        result = handler(event, None)
        payload = json.loads(result["body"]) if result.get("body") else None
        return int(result["statusCode"]), payload

    def post_archetype(self, body: dict[str, Any], *, key: str) -> Outcome:
        return self._call(
            archetypes.create_handler,
            "POST",
            f"{BASE}/archetype",
            body,
            {"Idempotency-Key": key},
        )

    def patch_archetype(self, archetype_id: str, body: dict[str, Any]) -> Outcome:
        return self._call(
            archetypes.item_handler,
            "PATCH",
            f"{BASE}/archetype/{archetype_id}",
            body,
        )

    def post_modifier(self, body: dict[str, Any], *, key: str) -> Outcome:
        return self._call(
            modifiers.create_handler,
            "POST",
            f"{BASE}/modifier",
            body,
            {"Idempotency-Key": key},
        )

    def patch_modifier(self, modifier_id: str, body: dict[str, Any]) -> Outcome:
        return self._call(
            modifiers.item_handler,
            "PATCH",
            f"{BASE}/modifier/{modifier_id}",
            body,
        )

    def patch_pattern(self, pattern_id: str, body: dict[str, Any]) -> Outcome:
        return self._call(
            pattern_handlers.item_handler,
            "PATCH",
            f"{BASE}/fulfillmentPattern/{pattern_id}",
            body,
        )


# --------------------------------------------------------------------------
# Request bodies
# --------------------------------------------------------------------------


def _archetype_body(
    code: str,
    *,
    applicable_modifiers: Sequence[str] = ("billingModel",),
    variants: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "code": code,
        "name": f"Archetype {code}",
        "pattern": {"id": P_MAIN},
        "ponrMilestone": "Delivery confirmed",
        "applicableModifiers": list(applicable_modifiers),
    }
    if variants is not None:
        body["patternVariants"] = variants
    return body


def _variant_install_pro() -> dict[str, Any]:
    return {
        "condition": [{"modifier": "install", "value": "pro"}],
        "pattern": {"id": P_VARIANT},
        "ponrMilestone": "Construction complete",
    }


# --------------------------------------------------------------------------
# Interleave helper and invariant reads
# --------------------------------------------------------------------------


def _interleave(
    env: RegistryEnv,
    outer: Callable[[], Outcome],
    inner: Callable[[], Outcome],
) -> tuple[Outcome, Outcome]:
    """Run ``inner`` to completion the first time ``outer`` writes the guard row."""
    inner_results: list[Outcome] = []

    def hook() -> None:
        inner_results.append(inner())

    env.db.interleave(_GUARD_FRAGMENT, hook)
    outer_result = outer()
    assert len(inner_results) == 1, "the interleave hook must fire exactly once"
    return outer_result, inner_results[0]


def _invariant_violations(db: ConcurrentDB) -> list[str]:
    """Read the committed state and list every violated registry invariant."""
    active = [
        row
        for row in db.tables["service_catalog_archetype"].values()
        if row.get("status") == "active"
    ]
    variants = list(db.tables["service_catalog_archetype_variant"].values())
    patterns = db.tables["service_catalog_pattern"]
    modifiers_by_code = {
        str(row["code"]): row for row in db.tables["service_catalog_modifier"].values()
    }
    violations: list[str] = []
    reservations: dict[str, list[str]] = {}
    for archetype in active:
        code = str(archetype["code"])
        archetype_id = str(archetype["id"])
        own_variants = [
            variant
            for variant in variants
            if str(variant.get("archetype_id")) == archetype_id
        ]
        references = [("base", str(archetype["pattern_id"]))]
        references.extend(
            ("variant", str(variant["pattern_id"])) for variant in own_variants
        )
        for reference, pattern_id in references:
            reservations.setdefault(pattern_id, []).append(f"{code} ({reference})")
            pattern = patterns.get(pattern_id)
            state = None if pattern is None else pattern.get("lifecycle_status")
            if state != "published":
                violations.append(
                    f"active archetype '{code}' references pattern "
                    f"'{pattern_id}' in state '{state}'"
                )
        for modifier_code in archetype.get("applicable_modifiers") or []:
            definition = modifiers_by_code.get(str(modifier_code))
            state = None if definition is None else definition.get("status")
            if state != "active":
                violations.append(
                    f"active archetype '{code}' references modifier "
                    f"'{modifier_code}' in state '{state}'"
                )
        for variant in own_variants:
            for pair in variant.get("condition") or []:
                modifier_code = str(pair.get("modifier"))
                value = pair.get("value")
                definition = modifiers_by_code.get(modifier_code)
                allowed = (
                    definition is not None
                    and definition.get("status") == "active"
                    and definition.get("value_type") == "enumerated"
                    and value in (definition.get("allowed_values") or [])
                )
                if not allowed:
                    violations.append(
                        f"active archetype '{code}' variant condition "
                        f"{modifier_code}={value} is not allowed"
                    )
    for pattern_id, owners in reservations.items():
        if len(owners) > 1:
            violations.append(
                f"pattern '{pattern_id}' is reserved by multiple active "
                f"archetypes: {', '.join(owners)}"
            )
    return violations


def assert_invariants(db: ConcurrentDB) -> None:
    violations = _invariant_violations(db)
    assert violations == [], f"registry invariant violated: {violations}"


def _active_pattern_refs(db: ConcurrentDB, pattern_id: str) -> list[str]:
    """Codes of active archetypes referencing the pattern (base or variant)."""
    owner_ids: list[str] = []
    for archetype in db.tables["service_catalog_archetype"].values():
        if archetype.get("status") != "active":
            continue
        if str(archetype["pattern_id"]) == pattern_id:
            owner_ids.append(str(archetype["id"]))
            continue
        for variant in db.tables["service_catalog_archetype_variant"].values():
            if (
                str(variant.get("archetype_id")) == str(archetype["id"])
                and str(variant.get("pattern_id")) == pattern_id
            ):
                owner_ids.append(str(archetype["id"]))
                break
    rows = db.tables["service_catalog_archetype"]
    return sorted(str(rows[aid]["code"]) for aid in owner_ids)


def _variant_conditions(db: ConcurrentDB, archetype_id: str) -> list[list[Any]]:
    return [
        list(variant.get("condition") or [])
        for variant in db.tables["service_catalog_archetype_variant"].values()
        if str(variant.get("archetype_id")) == archetype_id
    ]


# ==========================================================================
# (a) two concurrent POST /archetype over one published pattern
# ==========================================================================


def test_v1_a_two_concurrent_archetype_creates_one_201_one_400_naming_other(
    monkeypatch: pytest.MonkeyPatch, moto_table: Any
) -> None:
    env = RegistryEnv(monkeypatch)
    outer_code = "ship-and-bill"
    inner_code = "managed-hardware-service"

    outer_result, inner_result = _interleave(
        env,
        lambda: env.post_archetype(_archetype_body(outer_code), key="key-a-outer"),
        lambda: env.post_archetype(_archetype_body(inner_code), key="key-a-inner"),
    )

    # Exactly one 201 and one 400 naming the other (winning) archetype.
    assert inner_result[0] == 201, inner_result
    assert outer_result[0] == 400, outer_result
    assert outer_result[1]["reason"] == "InvalidInput"
    message = outer_result[1]["message"]
    assert inner_code in message, message
    assert P_MAIN in message, message
    assert "reserved by active archetype" in message, message

    # The loser's guard-row conflict forced the retry that re-validated.
    assert env.db.conflicts >= 1
    # Only the winner committed: one active archetype on the pattern.
    assert _active_pattern_refs(env.db, P_MAIN) == [inner_code]
    assert len(env.db.tables["service_catalog_archetype"]) == 1
    assert len(env.db.tables["service_catalog_outbox"]) == 1
    assert_invariants(env.db)
    assert env.publisher.published and len(env.publisher.published) == 1


# ==========================================================================
# (b) PATCH /fulfillmentPattern published -> retired vs archetype create
# ==========================================================================


def test_v1_b_pattern_retire_vs_archetype_create_create_wins_retire_409_naming_archetype(
    monkeypatch: pytest.MonkeyPatch, moto_table: Any
) -> None:
    env = RegistryEnv(monkeypatch)
    code = "ship-and-bill"

    retire_result, create_result = _interleave(
        env,
        lambda: env.patch_pattern(P_MAIN, {"lifecycleStatus": "retired"}),
        lambda: env.post_archetype(_archetype_body(code), key="key-b1-create"),
    )

    assert create_result[0] == 201, create_result
    assert retire_result[0] == 409, retire_result
    assert retire_result[1]["reason"] == "StateConflict"
    assert code in retire_result[1]["message"]
    assert "referenced by archetype" in retire_result[1]["message"]

    assert env.db.tables["service_catalog_pattern"][P_MAIN]["lifecycle_status"] == (
        "published"
    )
    assert (
        env.db.tables["service_catalog_archetype"][create_result[1]["id"]]["status"]
        == "active"
    )
    assert env.db.conflicts >= 1
    assert_invariants(env.db)


def test_v1_b_archetype_create_vs_pattern_retire_retire_wins_create_400_naming_retired_pattern(
    monkeypatch: pytest.MonkeyPatch, moto_table: Any
) -> None:
    env = RegistryEnv(monkeypatch)
    code = "ship-and-bill"

    create_result, retire_result = _interleave(
        env,
        lambda: env.post_archetype(_archetype_body(code), key="key-b2-create"),
        lambda: env.patch_pattern(P_MAIN, {"lifecycleStatus": "retired"}),
    )

    assert retire_result[0] == 200, retire_result
    assert create_result[0] == 400, create_result
    assert create_result[1]["reason"] == "InvalidInput"
    message = create_result[1]["message"]
    assert P_MAIN in message and "retired" in message, message

    assert env.db.tables["service_catalog_pattern"][P_MAIN]["lifecycle_status"] == (
        "retired"
    )
    assert [
        row
        for row in env.db.tables["service_catalog_archetype"].values()
        if row["code"] == code
    ] == []
    assert env.db.conflicts >= 1
    assert_invariants(env.db)
    assert _active_pattern_refs(env.db, P_MAIN) == []


# ==========================================================================
# (c) modifier retirement vs archetype create/edit
# ==========================================================================


def test_v1_c_modifier_retirement_vs_archetype_create_create_wins_retire_409(
    monkeypatch: pytest.MonkeyPatch, moto_table: Any
) -> None:
    env = RegistryEnv(monkeypatch)
    install_id = env.modifier_id("install")
    code = "ship-and-bill"

    retire_result, create_result = _interleave(
        env,
        lambda: env.patch_modifier(install_id, {"status": "retired"}),
        lambda: env.post_archetype(
            _archetype_body(code, applicable_modifiers=("install",)),
            key="key-c1-create",
        ),
    )

    assert create_result[0] == 201, create_result
    assert retire_result[0] == 409, retire_result
    assert retire_result[1]["reason"] == "StateConflict"
    message = retire_result[1]["message"]
    assert "install" in message and code in message, message
    assert "referenced by active archetype" in message, message

    assert env.db.tables["service_catalog_modifier"][install_id]["status"] == "active"
    assert env.db.conflicts >= 1
    assert_invariants(env.db)


def test_v1_c_modifier_retirement_vs_archetype_create_retire_wins_create_400(
    monkeypatch: pytest.MonkeyPatch, moto_table: Any
) -> None:
    env = RegistryEnv(monkeypatch)
    install_id = env.modifier_id("install")
    code = "ship-and-bill"

    create_result, retire_result = _interleave(
        env,
        lambda: env.post_archetype(
            _archetype_body(code, applicable_modifiers=("install",)),
            key="key-c2-create",
        ),
        lambda: env.patch_modifier(install_id, {"status": "retired"}),
    )

    assert retire_result[0] == 200, retire_result
    assert create_result[0] == 400, create_result
    assert create_result[1]["reason"] == "InvalidInput"
    assert "Modifier 'install' is in state 'retired'" in create_result[1]["message"]

    assert env.db.tables["service_catalog_modifier"][install_id]["status"] == "retired"
    assert [
        row
        for row in env.db.tables["service_catalog_archetype"].values()
        if row["code"] == code
    ] == []
    assert env.db.conflicts >= 1
    assert_invariants(env.db)


def test_v1_c_modifier_retirement_vs_archetype_edit_edit_wins_retire_409(
    monkeypatch: pytest.MonkeyPatch, moto_table: Any
) -> None:
    env = RegistryEnv(monkeypatch)
    install_id = env.modifier_id("install")
    code = "ship-and-bill"
    archetype_id = env.seed_archetype(code, applicable_modifiers=("billingModel",))

    retire_result, edit_result = _interleave(
        env,
        lambda: env.patch_modifier(install_id, {"status": "retired"}),
        lambda: env.patch_archetype(
            archetype_id, {"applicableModifiers": ["billingModel", "install"]}
        ),
    )

    assert edit_result[0] == 200, edit_result
    assert retire_result[0] == 409, retire_result
    assert retire_result[1]["reason"] == "StateConflict"
    message = retire_result[1]["message"]
    assert "install" in message and code in message, message
    assert "referenced by active archetype" in message, message

    assert env.db.tables["service_catalog_modifier"][install_id]["status"] == "active"
    assert (
        "install"
        in env.db.tables["service_catalog_archetype"][archetype_id][
            "applicable_modifiers"
        ]
    )
    assert env.db.conflicts >= 1
    assert_invariants(env.db)


def test_v1_c_modifier_retirement_vs_archetype_edit_retire_wins_edit_400(
    monkeypatch: pytest.MonkeyPatch, moto_table: Any
) -> None:
    env = RegistryEnv(monkeypatch)
    install_id = env.modifier_id("install")
    code = "ship-and-bill"
    archetype_id = env.seed_archetype(code, applicable_modifiers=("billingModel",))

    edit_result, retire_result = _interleave(
        env,
        lambda: env.patch_archetype(
            archetype_id, {"applicableModifiers": ["billingModel", "install"]}
        ),
        lambda: env.patch_modifier(install_id, {"status": "retired"}),
    )

    assert retire_result[0] == 200, retire_result
    assert edit_result[0] == 400, edit_result
    assert edit_result[1]["reason"] == "InvalidInput"
    assert "Modifier 'install' is in state 'retired'" in edit_result[1]["message"]

    assert env.db.tables["service_catalog_modifier"][install_id]["status"] == "retired"
    assert env.db.tables["service_catalog_archetype"][archetype_id][
        "applicable_modifiers"
    ] == ["billingModel"]
    assert env.db.conflicts >= 1
    assert_invariants(env.db)


# ==========================================================================
# (c) modifier allowedValues edit vs archetype create/edit adding the value
# ==========================================================================

_REMOVED_PRO = ["self", "takeover", "none"]


def test_v1_c_allowed_values_edit_vs_archetype_create_create_wins_edit_409(
    monkeypatch: pytest.MonkeyPatch, moto_table: Any
) -> None:
    env = RegistryEnv(monkeypatch)
    install_id = env.modifier_id("install")
    code = "ship-and-bill"

    edit_result, create_result = _interleave(
        env,
        lambda: env.patch_modifier(install_id, {"allowedValues": _REMOVED_PRO}),
        lambda: env.post_archetype(
            _archetype_body(
                code,
                applicable_modifiers=("install",),
                variants=[_variant_install_pro()],
            ),
            key="key-c5-create",
        ),
    )

    assert create_result[0] == 201, create_result
    assert edit_result[0] == 409, edit_result
    assert edit_result[1]["reason"] == "StateConflict"
    message = edit_result[1]["message"]
    assert "install" in message and "pro" in message and code in message, message
    assert "variant condition" in message, message

    assert env.db.tables["service_catalog_modifier"][install_id]["allowed_values"] == [
        "self",
        "pro",
        "takeover",
        "none",
    ]
    assert (
        env.db.tables["service_catalog_archetype"][create_result[1]["id"]]["status"]
        == "active"
    )
    assert env.db.conflicts >= 1
    assert_invariants(env.db)


def test_v1_c_allowed_values_edit_vs_archetype_create_edit_wins_create_400(
    monkeypatch: pytest.MonkeyPatch, moto_table: Any
) -> None:
    env = RegistryEnv(monkeypatch)
    install_id = env.modifier_id("install")
    code = "ship-and-bill"

    create_result, edit_result = _interleave(
        env,
        lambda: env.post_archetype(
            _archetype_body(
                code,
                applicable_modifiers=("install",),
                variants=[_variant_install_pro()],
            ),
            key="key-c6-create",
        ),
        lambda: env.patch_modifier(install_id, {"allowedValues": _REMOVED_PRO}),
    )

    assert edit_result[0] == 200, edit_result
    assert create_result[0] == 400, create_result
    assert create_result[1]["reason"] == "InvalidInput"
    message = create_result[1]["message"]
    assert "install" in message and "pro" in message, message

    assert env.db.tables["service_catalog_modifier"][install_id]["allowed_values"] == (
        _REMOVED_PRO
    )
    assert [
        row
        for row in env.db.tables["service_catalog_archetype"].values()
        if row["code"] == code
    ] == []
    assert env.db.conflicts >= 1
    assert_invariants(env.db)


def test_v1_c_allowed_values_edit_vs_archetype_edit_edit_wins_modifier_409(
    monkeypatch: pytest.MonkeyPatch, moto_table: Any
) -> None:
    env = RegistryEnv(monkeypatch)
    install_id = env.modifier_id("install")
    code = "ship-and-bill"
    archetype_id = env.seed_archetype(code, applicable_modifiers=("install",))

    edit_mod_result, edit_arch_result = _interleave(
        env,
        lambda: env.patch_modifier(install_id, {"allowedValues": _REMOVED_PRO}),
        lambda: env.patch_archetype(
            archetype_id, {"patternVariants": [_variant_install_pro()]}
        ),
    )

    assert edit_arch_result[0] == 200, edit_arch_result
    assert edit_mod_result[0] == 409, edit_mod_result
    assert edit_mod_result[1]["reason"] == "StateConflict"
    message = edit_mod_result[1]["message"]
    assert "install" in message and "pro" in message and code in message, message

    assert env.db.tables["service_catalog_modifier"][install_id]["allowed_values"] == [
        "self",
        "pro",
        "takeover",
        "none",
    ]
    assert _variant_conditions(env.db, archetype_id) == [
        [{"modifier": "install", "value": "pro"}]
    ]
    assert env.db.conflicts >= 1
    assert_invariants(env.db)


def test_v1_c_allowed_values_edit_vs_archetype_edit_modifier_wins_edit_400(
    monkeypatch: pytest.MonkeyPatch, moto_table: Any
) -> None:
    env = RegistryEnv(monkeypatch)
    install_id = env.modifier_id("install")
    code = "ship-and-bill"
    archetype_id = env.seed_archetype(code, applicable_modifiers=("install",))

    edit_arch_result, edit_mod_result = _interleave(
        env,
        lambda: env.patch_archetype(
            archetype_id, {"patternVariants": [_variant_install_pro()]}
        ),
        lambda: env.patch_modifier(install_id, {"allowedValues": _REMOVED_PRO}),
    )

    assert edit_mod_result[0] == 200, edit_mod_result
    assert edit_arch_result[0] == 400, edit_arch_result
    assert edit_arch_result[1]["reason"] == "InvalidInput"
    message = edit_arch_result[1]["message"]
    assert "install" in message and "pro" in message, message

    assert env.db.tables["service_catalog_modifier"][install_id]["allowed_values"] == (
        _REMOVED_PRO
    )
    assert _variant_conditions(env.db, archetype_id) == []
    assert env.db.conflicts >= 1
    assert_invariants(env.db)


# ==========================================================================
# (d) mutation check: suppressing the guard upsert breaks the invariant
# ==========================================================================


def test_v1_d_mutation_check_suppressing_guard_upsert_breaks_the_invariant(
    monkeypatch: pytest.MonkeyPatch, moto_table: Any
) -> None:
    env = RegistryEnv(monkeypatch)
    env.db.suppress(_GUARD_FRAGMENT)
    outer_code = "ship-and-bill"
    inner_code = "managed-hardware-service"

    outer_result, inner_result = _interleave(
        env,
        lambda: env.post_archetype(_archetype_body(outer_code), key="key-d-outer"),
        lambda: env.post_archetype(_archetype_body(inner_code), key="key-d-inner"),
    )

    # Without the guard write both transactions commit from the same snapshot.
    assert inner_result[0] == 201, inner_result
    assert outer_result[0] == 201, outer_result
    assert env.db.conflicts == 0
    assert sorted(_active_pattern_refs(env.db, P_MAIN)) == sorted(
        [outer_code, inner_code]
    )
    assert len(env.db.tables["service_catalog_archetype"]) == 2

    # The invariant reads detect the violation the normal test asserts absent.
    violations = _invariant_violations(env.db)
    assert violations, "suppressing the guard upsert must break the invariant"
    assert any(
        "reserved by multiple active archetypes" in item for item in violations
    ), violations
    with pytest.raises(AssertionError):
        assert_invariants(env.db)


# ==========================================================================
# (e) post-scenario invariant reads are asserted in every scenario above
# (f) OCC conflict on every attempt -> 503 with no outbox row
# ==========================================================================


def test_v1_f_occ_conflict_on_every_attempt_is_503_with_no_outbox_row(
    monkeypatch: pytest.MonkeyPatch, moto_table: Any
) -> None:
    env = RegistryEnv(monkeypatch)
    # Flip the injected conflict on at the guard upsert, so the read-only
    # authorization lookup before the write transaction still commits and
    # every write attempt (5) fails at commit.
    env.db.interleave(_GUARD_FRAGMENT, lambda: setattr(env.db, "always_conflict", True))

    status, body = env.post_archetype(_archetype_body("ship-and-bill"), key="key-f")

    assert status == 503, body
    assert body["reason"] == "ServiceUnavailable"
    assert env.db.conflicts == 5
    assert env.db.tables["service_catalog_outbox"] == {}
    assert env.db.tables["service_catalog_archetype"] == {}
    assert env.db.tables["service_catalog_registry_guard"] == {}
    assert env.publisher.published == []
    assert_invariants(env.db)

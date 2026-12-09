"""The simulator's domain logic (design §9 — task 7.1): the scripted
scenarios, the seeded-RNG derivation, the deterministic item-id derivation
and the TMF637/638/639 body parsing (action + order item reference + site).

Pure module — no I/O.

**Seeded-RNG derivation for identical replay.** A seeded RNG derived from
``(seed, scenario, update_counter, attempt)`` (the CPQ precedent's
derivation) decides injected latencies and failure injection, so the same
seed plus the same scenario replays the same outcome pattern (the spec's
"same seed replays identically").

**The inventory item id is deterministic** —
``inv-<sha256(seed|inventoryType|orderId|orderItemId|siteId)[:12]>`` — so
polling resolves it and replays are identical. The update record id is a
random UUID (not part of the outcome pattern).
"""

from __future__ import annotations

import hashlib
import random
from dataclasses import dataclass
from typing import Any, Literal

__all__ = [
    "SCENARIOS",
    "ScenarioInfo",
    "apply_scenario_body",
    "derive_rng",
    "deterministic_item_id",
    "parse_product_body",
    "parse_resource_body",
    "parse_service_body",
    "resolve_injection",
]

#: The four scripted scenarios (the contract's ``Scenario`` enum).
SCENARIOS: tuple[str, ...] = ("happy-path", "reject", "timeout", "late-confirm")

#: One-line descriptions (the contract's ``ScenarioInfo``).
SCENARIO_DESCRIPTIONS: dict[str, str] = {
    "happy-path": "Apply and confirm (in the response, or via callback in callback mode).",
    "reject": "TMF-shaped 409 rejection naming the reason; nothing applied (non-retryable).",
    "timeout": "No response within the read timeout; the update is applied late, so a same-key retry returns the original result.",
    "late-confirm": "Immediate 202 accepted; confirmation after the configured delay (exercises the polling fallback).",
}


@dataclass(frozen=True)
class ScenarioInfo:
    """One scenario catalogue entry (contract › ScenarioInfo)."""

    name: str
    description: str


def scenario_catalogue() -> list[ScenarioInfo]:
    return [ScenarioInfo(name, SCENARIO_DESCRIPTIONS[name]) for name in SCENARIOS]


#: The apply scenarios (design §9).
ApplyScenario = Literal["happy-path", "reject", "timeout", "late-confirm"]


# --------------------------------------------------------------------------
# Seeded-RNG derivation (design §9 — the CPQ precedent's derivation)
# --------------------------------------------------------------------------


def derive_rng(
    seed: str, scenario: str, update_counter: int, attempt: int
) -> random.Random:
    """The seeded RNG for one attempt: ``random.Random("<seed>|<scenario>|
    <counter>|<attempt>")`` — the same inputs always produce the same
    sequence, so the same seed plus the same scenario replays the same
    outcome pattern."""
    return random.Random(f"{seed}|{scenario}|{update_counter}|{attempt}")


@dataclass(frozen=True)
class Injection:
    """One attempt's deterministic injection under the seeded RNG."""

    latency_ms: int
    fails: bool


def resolve_injection(
    rng: random.Random, *, latency_ms: int, failure_rate: float
) -> Injection:
    """The injected latency (jittered around the configured base) and whether
    this attempt fails (the configured failure rate, RNG-decided)."""
    # The latency jitter is ±25% of the base (deterministic per seed).
    jitter = 0.75 + rng.random() * 0.5
    latency = int(latency_ms * jitter) if latency_ms > 0 else 0
    fails = failure_rate > 0 and rng.random() < failure_rate
    return Injection(latency_ms=latency, fails=fails)


# --------------------------------------------------------------------------
# Deterministic item-id derivation (design §9)
# --------------------------------------------------------------------------


def deterministic_item_id(
    *, seed: str, inventory_type: str, order_id: str, order_item_id: str, site_id: str
) -> str:
    """``inv-<sha256(seed|inventoryType|orderId|orderItemId|siteId)[:12]>`` —
    deterministic per seed + order item reference, so polling resolves it and
    replays are identical."""
    digest = hashlib.sha256(
        f"{seed}|{inventory_type}|{order_id}|{order_item_id}|{site_id}".encode()
    ).hexdigest()
    return f"inv-{digest[:12]}"


# --------------------------------------------------------------------------
# TMF637/638/639 body parsing (action + order item reference + site)
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class ParsedUpdate:
    """What the apply path extracted from one inbound TMF body."""

    action: Literal["activate", "terminate"]
    order_id: str
    order_item_id: str
    site_id: str


def _first_id(entries: Any) -> str | None:
    if isinstance(entries, list) and entries and isinstance(entries[0], dict):
        value = entries[0].get("id")
        return str(value) if value else None
    return None


def _order_id_from_characteristics(characteristics: Any) -> str:
    """The stamped ``galaxyOrderId`` characteristic (the Galaxy convention —
    TMF637/638/639 publish no order field)."""
    if not isinstance(characteristics, list):
        return ""
    for characteristic in characteristics:
        if (
            isinstance(characteristic, dict)
            and characteristic.get("name") == "galaxyOrderId"
        ):
            return str(characteristic.get("value", ""))
    return ""


def parse_product_body(body: dict[str, Any]) -> ParsedUpdate:
    """The TMF637 v4 ``Product`` body: ``status`` active/terminated; the
    order item reference rides ``productOrderItem[]``; the site rides
    ``place[]``."""
    status = str(body.get("status", "active"))
    action: Literal["activate", "terminate"] = (
        "terminate" if status == "terminated" else "activate"
    )
    order_item_id = _first_id(body.get("productOrderItem"))
    if not order_item_id:
        raise ValueError("product body carries no productOrderItem reference")
    site_id = _first_id(body.get("place")) or ""
    order_id = _order_id_from_characteristics(body.get("productCharacteristic"))
    return ParsedUpdate(
        action=action,
        order_id=order_id,
        order_item_id=order_item_id,
        site_id=site_id,
    )


def parse_service_body(body: dict[str, Any]) -> ParsedUpdate:
    """The TMF638 v4 ``Service`` body: ``state`` active/terminated."""
    state = str(body.get("state", "active"))
    action: Literal["activate", "terminate"] = (
        "terminate" if state == "terminated" else "activate"
    )
    order_item_id = _first_id(body.get("serviceOrderItem"))
    if not order_item_id:
        raise ValueError("service body carries no serviceOrderItem reference")
    site_id = _first_id(body.get("place")) or ""
    order_id = _order_id_from_characteristics(body.get("serviceCharacteristic"))
    return ParsedUpdate(
        action=action,
        order_id=order_id,
        order_item_id=order_item_id,
        site_id=site_id,
    )


def parse_resource_body(body: dict[str, Any]) -> ParsedUpdate:
    """The TMF639 v4 ``Resource`` body: the action maps onto the published
    fields (``usageState: idle`` / ``administrativeState: shutdown`` →
    terminate); the order item reference rides the ``galaxyOrderItemRef``
    characteristic; ``place`` is singular."""
    usage_state = str(body.get("usageState", "active"))
    administrative_state = str(body.get("administrativeState", "unlocked"))
    action: Literal["activate", "terminate"] = (
        "terminate"
        if usage_state == "idle" or administrative_state == "shutdown"
        else "activate"
    )
    order_item_id = ""
    order_id = ""
    for characteristic in body.get("resourceCharacteristic") or []:
        if not isinstance(characteristic, dict):
            continue
        name = characteristic.get("name")
        if name == "galaxyOrderItemRef":
            order_item_id = str(characteristic.get("value", ""))
        elif name == "galaxyOrderId":
            order_id = str(characteristic.get("value", ""))
    if not order_item_id:
        raise ValueError("resource body carries no galaxyOrderItemRef characteristic")
    place = body.get("place")
    site_id = str(place.get("id", "")) if isinstance(place, dict) else ""
    return ParsedUpdate(
        action=action,
        order_id=order_id,
        order_item_id=order_item_id,
        site_id=site_id,
    )


def apply_scenario_body(inventory_type: str, body: dict[str, Any]) -> ParsedUpdate:
    """Parse the inbound body by inventory type."""
    if inventory_type == "product":
        return parse_product_body(body)
    if inventory_type == "service":
        return parse_service_body(body)
    return parse_resource_body(body)

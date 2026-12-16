"""The seeded determinism primitive (design §3, §6 — task 3.1).

One derivation, used everywhere the simulators need randomness:

    frac(*parts) = int(sha256("|".join(str(p) for p in parts)).hexdigest()[:16], 16) / 16**16

Deterministic across processes and runs (no ``random`` module anywhere in
the package — a grep test pins this); every UUID/time/IO stays in the
request handlers. The deterministic ids derive from the same sha256:

- ``workId = <wo-|pj-> + sha256(seed|orderItemRef|siteRef|workType|idempotencyKey)[:12]``
  — distinct keys ⇒ distinct work; same key + refs ⇒ same id (idempotent
  replay is consistent; seeded replays are id-identical);
- rejection record id = ``rej-`` + ``sha256(seed|scenario|idempotencyKey|callCounter)[:12]``
  — replays record the same rejection pattern.
"""

from __future__ import annotations

import hashlib

__all__ = [
    "frac",
    "rejection_record_id",
    "sha256_hex",
    "work_id",
]


def sha256_hex(*parts: object) -> str:
    """The hex sha256 of ``"|".join(str(p) for p in parts)``."""
    joined = "|".join(str(part) for part in parts)
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()


def frac(*parts: object) -> float:
    """A deterministic fraction in [0, 1) from the joined parts (design §3).

    The first 16 hex digits (64 bits) of the sha256, scaled to [0, 1).
    """
    return int(sha256_hex(*parts)[:16], 16) / 16**16


def work_id(
    id_prefix: str,
    seed: str,
    order_item_ref: str,
    site_ref: str,
    work_type: str,
    idempotency_key: str,
) -> str:
    """``<prefix> + sha256(seed|orderItemRef|siteRef|workType|key)[:12]``."""
    digest = sha256_hex(seed, order_item_ref, site_ref, work_type, idempotency_key)
    return f"{id_prefix}{digest[:12]}"


def rejection_record_id(
    seed: str, scenario: str, idempotency_key: str, call_counter: int
) -> str:
    """``rej-`` + ``sha256(seed|scenario|idempotencyKey|callCounter)[:12]``."""
    digest = sha256_hex(seed, scenario, idempotency_key, call_counter)
    return f"rej-{digest[:12]}"

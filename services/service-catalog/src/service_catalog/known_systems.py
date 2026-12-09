"""The known-systems seam (design › Integration).

Call-step ``system`` values are names validated against :class:`KnownSystems`.
Until the integration-hub registry exists (change 7) the only implementation is
:class:`ConfigKnownSystems`, reading ``GALAXY_KNOWN_SYSTEMS`` (default
``cosmos,oso,nrm,cpq``).
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from typing import Protocol

__all__ = ["DEFAULT_KNOWN_SYSTEMS", "ConfigKnownSystems", "KnownSystems"]

DEFAULT_KNOWN_SYSTEMS = "cosmos,oso,nrm,cpq"
_SYSTEM_RE = re.compile(r"^[a-z][a-z0-9-]{0,31}$")


class KnownSystems(Protocol):
    def contains(self, system_id: str) -> bool: ...


class ConfigKnownSystems:
    """Configuration-backed known systems (fails fast on a malformed id)."""

    def __init__(self, systems: frozenset[str]) -> None:
        self._systems = systems

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> ConfigKnownSystems:
        source = os.environ if env is None else env
        raw = source.get("GALAXY_KNOWN_SYSTEMS", DEFAULT_KNOWN_SYSTEMS)
        ids = [part.strip() for part in raw.split(",") if part.strip()]
        for system_id in ids:
            if not _SYSTEM_RE.match(system_id):
                raise ValueError(
                    f"GALAXY_KNOWN_SYSTEMS contains an invalid system id: {system_id!r}"
                )
        return cls(frozenset(ids))

    def contains(self, system_id: str) -> bool:
        return system_id in self._systems

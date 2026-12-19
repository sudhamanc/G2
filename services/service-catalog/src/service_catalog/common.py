"""Shared domain helpers: TMF error constructors, id and body validation."""

from __future__ import annotations

import re
import uuid
from collections.abc import Collection, Mapping
from typing import Any, Protocol

from galaxy_common.db import Executor
from galaxy_common.tmf import TmfApiError, TmfErrorKind

__all__ = [
    "Doc",
    "TransitionSink",
    "canonical_uuid",
    "invalid_input",
    "not_found",
    "not_yet_effective",
    "parse_sites",
    "reject_unknown_keys",
    "require_uuid_or_404",
    "slugify",
    "state_conflict",
    "unknown_reference",
]

type Doc = dict[str, Any]


class TransitionSink(Protocol):
    """Receives every committed-in-this-transaction lifecycle transition.

    Implemented by :mod:`service_catalog.events` (task 5.1) to write the outbox
    row inside the same transaction; ``None`` means "no events" (unit tests).
    """

    def spec_transition(self, conn: Executor, spec: Doc, previous: str) -> None: ...

    def pattern_transition(
        self, conn: Executor, pattern: Doc, previous: str
    ) -> None: ...

    def rule_transition(self, conn: Executor, rule: Doc, previous: str) -> None: ...


def invalid_input(message: str) -> TmfApiError:
    return TmfApiError(TmfErrorKind.VALIDATION, reason="InvalidInput", message=message)


def state_conflict(message: str) -> TmfApiError:
    return TmfApiError(
        TmfErrorKind.STATE_CONFLICT, reason="StateConflict", message=message
    )


def not_yet_effective(message: str) -> TmfApiError:
    """409 ``NotYetEffective`` — the activation gate (design D6): ``validFrom``
    has not passed yet; state unchanged, no event."""
    return TmfApiError(
        TmfErrorKind.STATE_CONFLICT, reason="NotYetEffective", message=message
    )


def not_found() -> TmfApiError:
    return TmfApiError(TmfErrorKind.NOT_FOUND)


def unknown_reference(message: str) -> TmfApiError:
    return TmfApiError(
        TmfErrorKind.VALIDATION, reason="UnknownReference", message=message
    )


def canonical_uuid(value: object) -> str | None:
    """Lower-cased canonical UUID text, or ``None`` when ``value`` is not one."""
    if not isinstance(value, str) or len(value) != 36:
        return None
    try:
        parsed = uuid.UUID(value)
    except ValueError:
        return None
    return str(parsed)


def require_uuid_or_404(value: object) -> str:
    """Resource ids are UUIDs; anything else is simply not found."""
    canonical = canonical_uuid(value)
    if canonical is None:
        raise not_found()
    return canonical


def reject_unknown_keys(
    body: Mapping[str, Any], allowed: Collection[str], what: str
) -> None:
    """Closed bodies: an unknown key (mass assignment) is a 400 naming the key."""
    for key in body:
        if key not in allowed:
            raise invalid_input(f"{what}: unknown or immutable property '{key}'")


def slugify(text: str) -> str:
    """Server-derived family key: lower-case, runs of non-alphanumerics → ``-``."""
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


_SITE_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def parse_sites(raw: object) -> list[str]:
    """Site objects ``[{id, name?}]`` (contract ``Site``) → ordered site ids."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise invalid_input("sites must be an array of {id, name?} objects")
    ids: list[str] = []
    for index, site in enumerate(raw):
        if not isinstance(site, dict) or "id" not in site or set(site) - {"id", "name"}:
            raise invalid_input("A site must be an object {id, name?}")
        name = site.get("name")
        if name is not None and (not isinstance(name, str) or len(name) > 200):
            raise invalid_input(
                "A site name must be a string of at most 200 characters"
            )
        site_id = site["id"]
        if not isinstance(site_id, str) or not _SITE_ID_RE.match(site_id):
            raise invalid_input(
                f"sites[{index}].id must be a string matching "
                r"^[A-Za-z0-9._-]{1,64}$"
            )
        ids.append(site_id)
    return ids
